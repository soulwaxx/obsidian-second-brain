#!/usr/bin/env python3
"""JSON input and output for the Claude lifecycle shell adapter."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def obj(value):
    return value if isinstance(value, dict) else {}


def string(value):
    return value if isinstance(value, str) else ""


def fields(*values):
    encoded = [(str(value).lower() if isinstance(value, bool) else str(value)).encode("utf-8") for value in values]
    if any(b"\0" in value for value in encoded):
        raise ValueError("hook fields cannot contain NUL")
    sys.stdout.buffer.write(b"".join(value + b"\0" for value in encoded))


def output(value):
    print(json.dumps(value, ensure_ascii=True))


def hook_output(event, **details):
    output({"hookSpecificOutput": {"hookEventName": event, **details}})


def lifecycle_dir(vault):
    """Where run snapshots live for ``vault`` (``.vault-meta/lifecycle``, or the external state dir's ``lifecycle``).

    The resolver is config_contract.load_state_layout (one implementation of the search order); without the
    module (a broken install) the default layout is assumed. An unsafe state root reads as no marker.
    """
    if not vault:
        return ""
    from config_contract import load_state_layout

    module = load_state_layout()
    try:
        return str(module.resolve(vault, tolerate_unsafe_root=True).lifecycle) if module is not None else os.path.join(vault, ".vault-meta", "lifecycle")
    except OSError:
        return ""


def state_fix_owner(state, configured_owner, explicit_owner=None):
    """The ``--sync-owner`` value of the reviewed setup that clears a missing/unexpected state layout, else "".

    ``state-layout-missing``: the configured owner needs its marker. ``state-layout-unexpected``: a config that says
    ``obsidian-git`` in so many words is switching back (an interrupted switch is completed by it); otherwise the
    marker's owner is the one to adopt. The other state-layout codes have no setup fix (doctor names an inspection).
    """
    agreement = string(state.get("agreement"))
    if agreement.startswith("state-layout-unexpected"):
        return "obsidian-git" if explicit_owner == "obsidian-git" else string(state.get("markerOwner"))
    return string(configured_owner) if agreement.startswith("state-layout-missing") else ""


def config_file(path):
    """Trimmed like Pi and Pi Roam do; a blank ``OBSIDIAN_AGENT_CONFIG`` counts as unset."""
    return Path(path.strip() or "~/.config/obsidian-second-brain/properties.json").expanduser()


def config(path):
    from config_contract import (ProfileError, auto_recall_settings, default_config_path, load_config, profile_name,
                                 saved_python, semantic_settings, state_report, sync_settings, with_expanded_vault)

    path = config_file(path).absolute()
    refused, retained = None, None
    try:
        if profile_name() is not None:
            default_config_path()
    except ProfileError as exc:  # every write path treats it as a broken config; most refusals name no vault
        refused, retained = str(exc), exc.retained
    value, error = (retained, refused) if refused else load_config(path, for_guard=True)
    usable = value if not error else None
    flags = obj(obj(usable).get("features"))
    recall = auto_recall_settings(usable)
    semantic = semantic_settings(usable)
    # The invocation override wins over vaultPath exactly as in the hook; a layout that disagrees with
    # sync.owner is reported like a config error, so every write path the hook already refuses refuses it too.
    # The state view reads the config even when it is invalid (only its vaultPath and sync matter here), so a
    # run's stale snapshot can still be found and discarded at session start.
    override = "" if refused and not retained else os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    state = state_report(value, override)
    saved = saved_python(value)
    fields(path, override or string(obj(with_expanded_vault(value)).get("vaultPath")), error or state["agreement"] or "",
           flags.get("guard") is not False, flags.get("retrievalRefresh") is not False,
           recall["enabled"], recall["maxResults"], recall["tokenBudget"],
           all(semantic[key] is True for key in ("valid", "enabled", "refresh")),
           string(state["lifecycleDir"]), string(sync_settings(value)["owner"]),
           state_fix_owner(state, sync_settings(value)["owner"], obj(obj(value).get("sync")).get("owner")),
           # Only for a config that names an interpreter: the one it really names (the hook started from the
           # config's text), and whether the one running this can validate pages.
           *((saved, interpreter_gap()) if saved else ()))


def interpreter_gap():
    from python_probe import gap

    return gap()


def early(event, path, override):
    session = string(event.get("session_id"))
    data = {}
    if session or "prompt" in event:
        try:
            path = config_file(path)
            if path.is_file():  # a FIFO would block the prompt or the Bash call
                data = obj(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, RuntimeError):
            pass
    enabled = obj(obj(data.get("features")).get("autoRecall")).get("enabled") is True
    guess = override.strip() or string(data.get("vaultPath"))
    return session, str(Path(guess).expanduser()) if guess else "", enabled


def event_fields(operation, event, args):
    session = string(event.get("session_id"))
    agent = string(event.get("agent_id"))
    owner = ("claude:" + session + (":" + agent if agent else "")) if session else ""
    tool = obj(event.get("tool_input"))
    if operation in ("recall", "bash-pre"):
        session, guess, enabled = early(event, *args)
        if operation == "recall":
            fields(session, guess, enabled, string(event.get("prompt")), lifecycle_dir(guess))
        else:
            fields(session, guess, string(tool.get("command")), string(event.get("cwd")), lifecycle_dir(guess))
    elif operation == "start":
        fields(session, string(event.get("source")))
    elif operation == "write":
        fields(string(event.get("tool_name")), string(tool.get("file_path")) or string(tool.get("notebook_path")),
               owner, string(event.get("tool_use_id")), json.dumps(tool))
    elif operation == "finalize-read":
        fields(owner, string(tool.get("file_path")) or string(tool.get("path")))
    elif operation == "stop":
        fields(owner, event.get("stop_hook_active") is True,
               bool(event.get("background_tasks") or event.get("session_crons")), string(event.get("hook_event_name")))


def recall_notice(value):
    recall = obj(value.get("autoRecall"))
    if recall.get("enabled") is not True or recall.get("ready") is not False:
        return
    notice = f"Obsidian auto recall is enabled but not ready ({recall['reason']}); prompts get no wiki recall until it is."
    if recall.get("nextActions"):
        action = recall["nextActions"][0]
        notice += f" Next: {action['summary']}"
        if action.get("argv") is not None:
            def quote(arg):
                return "'" + arg.replace("'", "'\\''") + "'"

            env = "".join(f"{key}={quote(value)} " for key, value in obj(action.get("env")).items())
            argv = " ".join(map(quote, action["argv"]))
            notice += f" {env}{argv}"
    print(notice)


def main(operation, args):
    if operation == "config":
        config(*args)
    elif operation == "repair":
        from config_contract import repair_target

        return 0 if repair_target(*args) else 1
    elif operation == "unknown-vault-write":
        from config_contract import unknown_vault_refuses

        return 1 if unknown_vault_refuses(*args) else 0
    elif operation == "deny":
        hook_output("PreToolUse", permissionDecision="deny", permissionDecisionReason=args[0])
    elif operation == "context":
        hook_output(args[0], additionalContext=args[1])
    elif operation == "system":
        output({"systemMessage": args[0]})
    elif operation == "block-stop":
        output({"decision": "block", "reason": args[0]})
    else:
        value = json.load(sys.stdin)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        if operation == "recall-notice":
            recall_notice(value)
        elif operation == "detect-result":
            summary = value.get("summary")
            notice = value.get("modelNotice")
            if summary is None:
                fields(value["status"], "")
            else:
                response = {"systemMessage": summary}
                if notice:
                    if args[0] == "true":
                        response["systemMessage"] += " " + notice
                    else:
                        response["hookSpecificOutput"] = {"hookEventName": "Stop", "additionalContext": notice}
                fields(value["status"], json.dumps(response))
        else:
            event_fields(operation, value, args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1], sys.argv[2:]))
    except (ValueError, OSError) as exc:
        print(f"obsidian hook JSON: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
