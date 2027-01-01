#!/usr/bin/env python3
"""Safely scaffold the minimal OKF v0.3 structure in an Obsidian vault."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

from module_loading import load_source
from wiki_lifecycle import (GIT_SCOPES, LifecycleError, _git_directory_ignored, _git_ignore_record, git_worktree, layout,
                            load_state, locked, visible_outputs)
from config_contract import (EXTERNAL_SYNC_OWNERS as EXTERNAL_OWNERS, OBSIDIAN_GIT_ID, REMOVED_FLAGS, SYNC_OWNERS,
                             ProfileError, default_config_path, env_prefix, load_config, obsidian_git_diagnostics, profile_name,
                             saved_python, selection_env, sync_settings, symlinked_config_component,
                             system_path_alias as _system_path_alias, validate_config)
from python_probe import Refusal, probe_interpreter
import fs_probe
import owner_switch
from owner_switch import NamedError, _read_regular

ROOT = Path(__file__).resolve().parents[1]
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"
sys.path.insert(0, str(MIDDLEWARE))
from ownership import JOURNAL_NAME, LOCK_NAME, journal_location, record_created
import state_layout
from sync import root_frontmatter, seed_decision
QUICKSTART = """---\ntype: note\ntitle: Quickstart\ndescription: Entry point and backlog for this vault.\n---\n# Quickstart\n\nThis wiki is the entry point for knowledge in this Obsidian vault. Add substantive pages as the vault grows; generated indexes provide navigation.\n\n## Backlog\n\n- Add topics and source references as needed.\n"""

OBSIDIAN_GIT_PROFILE = {
    "autoSaveInterval": 5,
    "autoBackupAfterFileChange": True,
    "differentIntervalCommitAndPush": False,
    "autoPushInterval": 0,
    "autoPullInterval": 8,
    "autoPullOnBoot": True,
    "autoCommitOnlyStaged": False,
    "disablePush": False,
    "pullBeforePush": True,
    "squashCommitsBeforePush": False,
}


def config_path(configure_vault: Path | None = None) -> Path:
    """The selected config; with ``configure_vault``, ``--configure`` may create or repair a selected profile."""
    if profile_name():
        return default_config_path(configure_vault=configure_vault)
    path = Path(os.environ.get(
        "OBSIDIAN_AGENT_CONFIG",
        str(Path.home() / ".config/obsidian-second-brain/properties.json"),
    )).expanduser().absolute()
    return path


def config_text(vault: Path, sync_owner: str | None = None, python: str | None = None, explicit: bool = False) -> str:
    content = {"vaultPath": str(vault), **({"python": python} if python else {})}
    # obsidian-git is the value an absent key already means; a switch writes it, so that an interrupted one shows.
    if sync_owner in EXTERNAL_OWNERS or explicit:
        content["sync"] = {"owner": sync_owner}
    return json.dumps(content, indent=2) + "\n"


def _setup_config(config: Path, configure: bool) -> tuple[dict | None, str | None, dict]:
    """``load_config``, except that ``--configure`` reads past the removed 3.x keys it deletes.

    The third value holds the removed keys and their values; the config returned no longer has them and is
    validated as usual.
    """
    data, error = load_config(config)
    features = data.get("features") if data else None
    if not configure or not isinstance(features, dict):
        return data, error, {}
    removed = {name: features[name] for name in REMOVED_FLAGS if name in features}
    if not removed:
        return data, error, {}
    kept = {name: value for name, value in features.items() if name not in removed}
    return (*validate_config({**data, "features": kept}, config), removed)


def _bound_vaults(vault: Path) -> list[Path]:
    """The vaults whose unfinished work is bound to this config: the one set up and any ``OBSIDIAN_VAULT_PATH`` one.

    One entry per existing directory, in one fixed order, so two runs never lock two vaults in opposite orders.
    """
    override = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    found: dict[tuple[int, int], Path] = {}
    for item in (vault, Path(override).expanduser().resolve()) if override else (vault,):
        try:
            info = os.stat(item)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISDIR(info.st_mode):
            found.setdefault((info.st_dev, info.st_ino), item)
    return [found[key] for key in sorted(found)]


def _refuse_unfinished_work(vault: Path) -> None:
    """A batch approval is bound to the config's exact bytes, so nothing may be unfinished when keys are removed."""
    batch = load_source("bootstrap_wiki_batch", str(Path(__file__).with_name("wiki_batch.py")))
    try:
        batches = batch.batch_status(vault)
        state = load_state(layout(vault, False)[1], vault.resolve(strict=True))
    except RuntimeError as exc:
        raise NamedError("unfinished-work", f"unfinished wiki work cannot be ruled out, so nothing was changed: {exc}") from exc
    retry = "a pending retrieval retry"
    found = [text for present, text in (
        (batches["unfinishedCount"], f"{batches['unfinishedCount']} unfinished page batch(es)"),
        (batches["unreadable"], f"{batches['unreadable']} unreadable batch journal(s)"),
        (state["pending"], "an unfinished lifecycle update"),
        (state.get("retrieval"), retry)) if present]
    if not found:
        return
    if found == [retry]:  # only the index is behind, and `build` runs with the removed keys still in the config
        argv = [sys.executable, str(Path(__file__).resolve().with_name("obsidian-second-brain.py")),
                "build", "--vault", str(vault)]
        remedy = f"Clear it with `{env_prefix(selection_env(config_path(vault)))}{shlex.join(argv)}`, then preview again"
    else:
        remedy = ("Finish or recover it with the release that started it (`doctor --json` lists it), then preview again. "
                  "If this release started it before the removed keys were added, restoring the exact config it was "
                  "started with lets it finish")
    raise NamedError("unfinished-work", f"{vault} has {' and '.join(found)}; nothing was changed. {remedy}")


@contextlib.contextmanager
def _no_unfinished_work(vaults: list[Path]):
    """Refuse unfinished work, and keep batch and lifecycle writers out until the config is replaced.

    The locks are batch apply's, taken in its order. A lock is taken only where its directory already exists: the
    ignore rules are not written or checked yet. Without it, a release that still reads the removed keys could start
    work there between the check and the config write.
    """
    for item in vaults:
        _refuse_unfinished_work(item)
    with contextlib.ExitStack() as held:
        for item in vaults:
            try:
                life, _, lifecycle_lock = layout(item, False)
            except LifecycleError as exc:
                raise NamedError("unfinished-work", str(exc)) from exc
            if (life / "batches").is_dir():
                held.enter_context(locked(life / "batches/writer.lock"))
            if life.is_dir():
                held.enter_context(locked(lifecycle_lock))
        for item in vaults:
            _refuse_unfinished_work(item)
        yield


def _stored_owner(config: Path, vault: Path, configure: bool, moved: str | None = None) -> tuple[str | None, bool]:
    """``(owner, explicit)`` of an existing, readable config that applies to ``vault``; else ``(None, False)``.

    A config applies when its ``vaultPath`` resolves (canonical real path) to ``vault``, or, for ``--configure``
    only, when it selects no vault yet (the reviewed configuration retargets it and keeps its ``sync`` block) or the
    path a moved vault had (``moved``). A config
    that selects another vault says nothing about this one: its owner is never inherited (``plan_for`` refuses
    such a config later, as before). An unreadable config is refused later by the unchanged config checks, so it
    is not an error here.
    """
    if not config.exists():
        return None, False
    data, error, _ = _setup_config(config, configure)
    if error or not isinstance(data, dict):
        return None, False
    configured = data.get("vaultPath")
    if configured:
        if os.path.realpath(os.path.expanduser(configured)) not in {os.path.realpath(vault), moved}:
            return None, False
    elif not configure:
        return None, False
    sync = data.get("sync")
    return sync_settings(data)["owner"], isinstance(sync, dict) and sync.get("owner") is not None


def require_sync_owner(config: Path, configure: bool, sync_owner: str | None, vault: Path) -> None:
    """Entry-point rules for ``--sync-owner``.

    Reviewed configuration that would create a NEW config needs an explicit flag (``sync-owner-required``). A
    scaffold-only run never edits the config, so an external flag that differs from the owner stored by this
    vault's own config would leave a marker the config disagrees with: it is refused (``sync-owner-config-mismatch``)
    and ``--configure`` is the way to change the owner. (The way back to ``obsidian-git`` is checked by the plan.)
    """
    if configure and sync_owner is None and not config.exists():
        raise NamedError("sync-owner-required", "a new integration config needs an explicit --sync-owner "
                         f"({', '.join(SYNC_OWNERS)}); there is no implicit default for a new config")
    if not configure and sync_owner in EXTERNAL_OWNERS:
        stored, _ = _stored_owner(config, vault, False)
        if stored is not None and stored != sync_owner:
            raise NamedError("sync-owner-config-mismatch",
                             f"--sync-owner {sync_owner} differs from the config's sync.owner \"{stored}\" for this vault, and "
                             "scaffold-only setup never edits the config; preview again with --configure to change it "
                             "(or omit --sync-owner); nothing was changed")


def _owner_plan(vault: Path, config: Path, configure: bool, requested: str | None,
                moved_from: str | None = None, replace: bool = False) -> dict:
    """Decide the effective ``sync.owner`` and, for an external owner, the state-layout steps. Reads only.

    ``requested`` is ``--sync-owner``. An existing config keeps its stored owner when it is absent; a new
    config needs it. Switching to ``external``/``none`` also plans the ownership-journal copy. ``switching`` is
    true for ``--sync-owner obsidian-git`` on a vault that has, or is configured with, an external state layout;
    ``owner_switch.switch_plan`` then plans the way back.
    """
    if requested is not None and requested not in SYNC_OWNERS:
        raise NamedError("sync-owner-invalid", f"--sync-owner must be one of {', '.join(SYNC_OWNERS)}")
    back = requested == "obsidian-git"
    if (moved_from is not None or replace) and not (back and configure):
        raise NamedError("sync-owner-switch-requires-configure",
                         "--moved-from and --replace-ownership-record require --configure --sync-owner obsidian-git")
    old = None
    if back and configure:
        data = _setup_config(config, True)[0] if config.exists() else None
        try:
            old = owner_switch.moved_source(vault, (data or {}).get("vaultPath"), moved_from)
        except state_layout.StateLayoutError as exc:
            raise NamedError(exc.code, str(exc)) from exc
    stored, explicit = _stored_owner(config, vault, configure, old)
    target = requested or stored or "obsidian-git"
    plan = {"effective": target, "stored": stored, "storedExplicit": explicit, "requested": requested,
            "movedFrom": old, "switching": False}
    if back:
        # This vault's own marker (or its own config) only; another vault's config or marker never counts.
        # An unsafe state root is tolerated only when this vault's own config already says obsidian-git;
        # otherwise the owner is unknown and an unreadable marker must refuse, never fall back to .vault-meta.
        try:
            layout_owner = state_layout.resolve(vault, tolerate_unsafe_root=stored == "obsidian-git").sync_owner
        except state_layout.StateLayoutError as exc:
            raise NamedError(exc.code, str(exc)) from exc
        plan["switching"] = bool(stored in EXTERNAL_OWNERS or layout_owner or old)
        if plan["switching"] and not configure:
            raise NamedError("sync-owner-switch-requires-configure",
                             f"switching from \"{layout_owner or stored}\" back to \"obsidian-git\" changes the config; "
                             "preview it with --configure; nothing was changed")
        if replace and not plan["switching"]:
            raise NamedError("ownership-replace-not-applicable",
                             "--replace-ownership-record applies only to a switch back to obsidian-git")
    if target not in EXTERNAL_OWNERS:
        return plan
    layout = state_layout.resolve(vault)
    root = state_layout.external_root(vault)
    marker_action = ("none" if layout.sync_owner == target else "update") if layout.external else "create"
    plan.update(layout=layout, root=root, markerAction=marker_action, journalCopy=None)
    if stored in (None, "obsidian-git"):
        source = journal_location(vault)
        data = _read_regular(source, "ownership journal") if source is not None else None
        if data is not None:
            destination = root / JOURNAL_NAME
            existing = _read_regular(destination, "state journal")
            if existing is None:
                plan["journalCopy"] = {"source": str(source), "destination": str(destination),
                                       "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            elif existing != data and not layout.external:
                raise NamedError("ownership-journal-conflict",
                                 f"{destination} already holds a different ownership journal than {source}; "
                                 "neither was changed. Resolve it manually, then preview again")
    return plan


def _probe_directory(vault: Path) -> Path:
    """The vault, or its nearest existing ancestor while the vault does not exist yet."""
    return next(p for p in (vault, *vault.parents) if p.exists())


def hook_owned_log(path: Path) -> bool:
    """Recognize the lifecycle hook's dated update-log format conservatively."""
    try:
        lines = path.read_text(encoding="utf-8").lstrip("\ufeff").splitlines()
    except (OSError, UnicodeError):
        return False
    lines = [line for line in lines if line.strip()]
    if not lines or lines[0] != "# Directory Update Log":
        return False
    saw_date = False
    for line in lines[1:]:
        if re.fullmatch(r"## \d{4}-\d{2}-\d{2}", line):
            saw_date = True
        elif not re.match(r"\* \*\*(?:Creation|Update)\*\*:", line):
            return False
    return saw_date and any(re.match(r"\* \*\*(?:Creation|Update)\*\*:", line) for line in lines[1:])


def _sync_reason(result: subprocess.CompletedProcess) -> str:
    """Why sync.py failed: it prints refusals and directory errors as [ERROR] lines on stdout, the rest on stderr."""
    # The root index is checked again for every directory, so one problem can be printed many times.
    errors = list(dict.fromkeys(line for line in result.stdout.splitlines() if line.startswith("[ERROR] ")))
    if len(errors) > 20:
        errors[20:] = [f"... and {len(errors) - 20} more"]
    return "\n".join(filter(None, [result.stderr.strip(), *errors]))


def _configured_python(data: dict | None, python: str | None) -> str:
    """The interpreter ``--configure`` saves: ``--python``, else the saved one, else the one running setup; checked."""
    saved = saved_python(data)
    try:
        checked = probe_interpreter(python or saved or None)[0]
    except Refusal as exc:
        raise ValueError(str(exc)) from exc
    # Naming the saved path keeps its spelling, so the plan hash does not depend on the flag.
    return saved if saved and python in (None, "", saved) else checked


def plan_for(vault: Path, config: Path, configure: bool = False, sync_owner: str | None = None,
             python: str | None = None, moved_from: str | None = None, replace_record: bool = False) -> dict:
    if python is not None and not configure:
        raise ValueError("--python requires --configure; scaffold-only setup never edits the config")
    interpreter = None
    if vault.exists() and (not vault.is_dir() or vault.is_symlink()):
        raise ValueError("vault must be a directory, not a symlink or file")
    if not vault.exists():
        ancestor = next((p for p in (vault, *vault.parents) if p.exists()), None)
        if ancestor is None or not ancestor.is_dir():
            raise ValueError("vault parent must be an existing directory")
    owner = _owner_plan(vault, config, configure, sync_owner, moved_from, replace_record)
    # An external owner never reads, seeds or requires anything under .obsidian, never writes .gitignore
    # and never runs the Git ignore/tracked probes: package state lives outside the vault.
    external = owner["effective"] in EXTERNAL_OWNERS
    for entry in (vault / "wiki",) if external else (vault / "wiki", vault / ".obsidian"):
        if entry.is_symlink():
            raise ValueError(f"refusing symlinked vault path: {entry}")
        if entry.is_dir() and any(child.is_symlink() for child in entry.rglob("*")):
            raise ValueError(f"refusing symlink in vault settings/wiki tree: {entry}")
    wiki = vault / "wiki"
    obsidian = vault / ".obsidian"
    if not external and obsidian.exists() and not obsidian.is_dir():
        raise ValueError(f"collision: {obsidian} exists and is not a directory")
    if wiki.exists() and not wiki.is_dir():
        raise ValueError(f"collision: {wiki} exists and is not a directory")
    if wiki.exists():
        for path in wiki.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"refusing symlink in wiki tree: {path}")

    if (component := symlinked_config_component(config)) is not None:
        raise ValueError(f"refusing symlinked agent config path: {component}")
    # Configuration only changes settings; existing logs remain untouched.
    if wiki.exists() and not configure:
        for path in wiki.rglob("*"):
            if path.name.casefold() == "log.md":
                if not path.is_file() or path.parent != wiki or not hook_owned_log(path):
                    raise ValueError(f"collision: existing user-owned log is not safe for bootstrap; preserving it: {path}")

    writes = {}
    dirs = []
    if not vault.exists():
        missing = []
        parent = vault
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        dirs.extend(str(path) for path in reversed(missing))
    for d in (wiki,) if external else (vault / ".obsidian", wiki):
        if not d.exists() and (not configure or d != wiki):
            dirs.append(str(d))
    quick = wiki / "quickstart.md"
    if quick.exists() and not quick.is_file():
        raise ValueError(f"collision: {quick} exists and is not a file")
    if not configure and not quick.exists():
        writes[str(quick)] = QUICKSTART
    if not (vault / ".obsidian").exists():
        # Creating the directory itself is an intentional Obsidian vault marker.
        pass

    if not config.parent.exists() and configure:
        dirs.append(str(config.parent))
    config_status = {"configuredForVault": False, "migrationRequired": bool(config.exists())}
    config_differences = {}
    if config.exists():
        data, config_error, removed = _setup_config(config, configure)
        if config_error:
            raise ValueError(f"existing agent config is invalid; preserving it: {config_error}")
        data = data or {}
        configured = data.get("vaultPath")
        if (configured and Path(configured).expanduser().resolve() != vault.resolve()
                and os.path.realpath(os.path.expanduser(configured)) != owner["movedFrom"]):
            raise ValueError(f"existing agent config points elsewhere; preserving it: {config}")
        if configured:
            config_status = {"configuredForVault": True}
        if configure:
            if removed:
                for item in _bound_vaults(vault):
                    _refuse_unfinished_work(item)
            migrated = dict(data)
            for name, value in removed.items():
                config_differences[f"features.{name}"] = {"from": value, "to": "<removed>"}
            if migrated.get("vaultPath") != str(vault):
                config_differences["vaultPath"] = {
                    "from": migrated.get("vaultPath", "<missing>"), "to": str(vault)}
                migrated["vaultPath"] = str(vault)
            if sync_owner is not None and (sync_owner != owner["stored"]
                                           or owner["switching"] and not owner["storedExplicit"]):
                sync_block = migrated.get("sync") if isinstance(migrated.get("sync"), dict) else {}
                config_differences["sync.owner"] = {
                    "from": owner["stored"] if owner["storedExplicit"] else "<missing>", "to": sync_owner}
                migrated["sync"] = {**sync_block, "owner": sync_owner}
            interpreter = _configured_python(data, python)
            if migrated.get("python") != interpreter:
                config_differences["python"] = {"from": migrated.get("python") or "<missing>", "to": interpreter}
                migrated["python"] = interpreter
            if config_differences:
                writes[str(config)] = {"content": json.dumps(migrated, indent=2) + "\n",
                                       "preimage": config.read_bytes().decode("utf-8")}
            config_status = {"configuredForVault": True, "migration": bool(config_differences)}
    elif configure:
        interpreter = _configured_python(None, python)
        config_differences = {"vaultPath": {"from": "<missing>", "to": str(vault)},
                              "python": {"from": "<missing>", "to": interpreter}}
        if sync_owner in EXTERNAL_OWNERS or owner["switching"]:
            config_differences["sync.owner"] = {"from": "<missing>", "to": sync_owner}
        writes[str(config)] = config_text(vault, sync_owner, interpreter, owner["switching"])
        config_status = {"configuredForVault": True, "migration": False}

    switch = None
    if owner["switching"]:
        switch = owner_switch.switch_plan(vault, config, stored=owner["stored"], old=owner["movedFrom"],
                                          replace=replace_record, interpreter=interpreter)
        dirs.extend(switch["directories"])

    # Obsidian Git is operator-installed. Preview readiness without requiring it
    # for the independent wiki scaffold.
    settings_path = obsidian / "plugins" / OBSIDIAN_GIT_ID / "data.json"
    plugin_errors = [] if external else [message for _, message in obsidian_git_diagnostics(vault)]
    profile_diffs = {}
    if configure and not external and not plugin_errors:
        profile_exists = settings_path.exists()
        if profile_exists:
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                if not isinstance(settings, dict):
                    raise ValueError("settings must be a JSON object")
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"cannot read Obsidian Git settings: {exc}")
        else:
            settings = {}
        if not profile_exists:
            profile_diffs = {key: {"from": "<missing>", "to": value} for key, value in OBSIDIAN_GIT_PROFILE.items()}
            writes[str(settings_path)] = {"content": json.dumps(OBSIDIAN_GIT_PROFILE, indent=2) + "\n"}

    ignore_path = vault / ".gitignore"
    ignore_lines = ["/.vault-meta/retrieval/", "/.vault-meta/lifecycle/",
                    "/.vault-meta/okf-index-ownership.json", "/.vault-meta/okf-index-ownership.lock",
                    ".obsidian/workspace.json", ".obsidian/workspace-mobile.json"]
    ignore_diffs = []
    ignore_diagnostics = []
    if configure and not external:
        if ignore_path.is_symlink():
            raise ValueError(f"refusing symlinked ignore file: {ignore_path}")
        # Read as bytes, like the config: apply compares the preimage exactly, so CRLF must survive.
        existing_ignore = ignore_path.read_bytes().decode("utf-8") if ignore_path.exists() else ""
        newline = "\r\n" if "\r\n" in existing_ignore else "\n"
        is_git = vault.exists() and git_worktree(vault) is not None
        missing_ignore = [line for line in ignore_lines if line not in existing_ignore.splitlines()]
        if is_git:
            for label in GIT_SCOPES:
                rule = f"/.vault-meta/{label}/"
                if rule not in missing_ignore and visible_outputs(vault, label):
                    missing_ignore.append(rule)
            for rule, probe in (("/.vault-meta/okf-index-ownership.json", ".vault-meta/okf-index-ownership.json"),
                                ("/.vault-meta/okf-index-ownership.lock", ".vault-meta/okf-index-ownership.lock")):
                winner = _git_ignore_winner(vault, probe)
                if not winner or winner.startswith("!"):
                    if rule not in missing_ignore:
                        missing_ignore.append(rule)
            tracked = subprocess.run(["git", "-C", str(vault), "ls-files", "--",
                                      ".vault-meta/retrieval", ".vault-meta/lifecycle",
                                      ".vault-meta/okf-index-ownership.json", ".vault-meta/okf-index-ownership.lock"],
                                    text=True, capture_output=True, check=False)
            if tracked.returncode:
                raise OSError("git ls-files failed while checking derived state")
            if tracked.stdout.strip():
                ignore_diagnostics.append("derived retrieval/lifecycle/ownership state is already tracked; setup will not untrack or stage it")
        ignore_diffs = missing_ignore
        if missing_ignore:
            separator = "" if not existing_ignore or existing_ignore.endswith("\n") else newline
            ignore_content = existing_ignore + separator + newline.join(missing_ignore) + newline
            if ignore_path.exists():
                writes[str(ignore_path)] = {"content": ignore_content, "preimage": existing_ignore}
            else:
                writes[str(ignore_path)] = ignore_content

    # Only the separate scaffold operation plans pages/indexes. Configuration
    # migration must not synthesize a quickstart or converge existing navigation.
    okf_version = None
    if not configure:
        with tempfile.TemporaryDirectory(prefix="okf-bootstrap-") as temp:
            trial = Path(temp) / "vault"
            trial.mkdir()
            trialwiki = trial / "wiki"
            if wiki.exists():
                shutil.copytree(wiki, trialwiki)
            else:
                trialwiki.mkdir()
            if not (trialwiki / "quickstart.md").exists():
                (trialwiki / "quickstart.md").write_text(QUICKSTART, encoding="utf-8")
            # A root index without frontmatter gets the version the middleware seeds: 0.3 only when the
            # wiki is v0.3-ready, else 0.2. Show which and why; the sync below applies the same rule.
            trial_root = trialwiki / "index.md"
            try:
                seeded = root_frontmatter(trial_root.read_bytes() if trial_root.is_file() else None) is None
            except OSError:
                seeded = False  # the middleware run below reports an unreadable root index
            if seeded:
                decision = seed_decision(trial)
                okf_version = {"declares": decision["version"], "reason": decision["reason"]}
            result = subprocess.run(
                [sys.executable, str(MIDDLEWARE / "sync.py"), str(trial), "--no-adopt", "--dry-run"],
                text=True, capture_output=True, check=False,
            )
            if result.returncode:
                raise ValueError("bundled index middleware failed: " + _sync_reason(result))
            generated = subprocess.run(
                [sys.executable, str(MIDDLEWARE / "sync.py"), str(trial), "--no-adopt"],
                text=True, capture_output=True, check=False,
            )
            if generated.returncode:
                raise ValueError("bundled index middleware failed: " + _sync_reason(generated))
            middleware_indexes = {}
            for line in result.stdout.splitlines():
                if not line.startswith("[") or "] " not in line:
                    continue
                status, remainder = line[1:].split("] ", 1)
                rel = remainder.rsplit(" (", 1)[0]
                if not rel.endswith("index.md") or status not in {"DRY-RUN", "OK"}:
                    continue
                middleware_indexes[rel] = status
                content = (trial / rel).read_text(encoding="utf-8")
                target = wiki.parent / rel
                if target.exists() and target.read_text(encoding="utf-8") != content:
                    raise ValueError(f"collision: middleware would overwrite existing {target}")
                if status == "DRY-RUN" and not target.exists():
                    writes[str(target)] = content

            if wiki.exists():
                for target in wiki.rglob("*"):
                    if target.is_file() and target.name.casefold() == "index.md":
                        rel = target.relative_to(vault).as_posix()
                        if rel not in middleware_indexes:
                            raise ValueError(f"collision: existing index has no canonical middleware content: {target}")
    # Bind confirmation to all inputs used by the plan, not merely its output:
    # edits to existing wiki/config/settings invalidate a previously reviewed hash.
    observed = hashlib.sha256()
    for base in (wiki,) if external else (wiki, vault / ".obsidian"):
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                observed.update(str(path.relative_to(vault)).encode())
                if path.is_file():
                    observed.update(path.read_bytes())
    if config.exists():
        observed.update(str(config).encode())
        observed.update(config.read_bytes())
    if not external and ignore_path.exists():
        observed.update(str(ignore_path).encode())
        observed.update(ignore_path.read_bytes())
    # A quickstart in a pre-existing wiki remains user-owned and is never rewritten.
    write_items = []
    for path, value in sorted(writes.items()):
        item = {"path": path, **(value if isinstance(value, dict) else {"content": value})}
        write_items.append(item)
    if switch:
        # The config first, so that it and the owner marker disagree and every writer refuses from then on;
        # the backup and the ownership record last.
        write_items.sort(key=lambda item: item["path"] != str(config))
        write_items += switch["writes"]
    external_plan = {}
    if external:
        copy = owner["journalCopy"]
        if dirs or writes or copy or owner["markerAction"] != "none":
            # Apply measures the filesystem first; the probe creates and removes one temporary directory.
            external_plan["filesystemProbe"] = {
                "directory": str(_probe_directory(vault)),
                "note": "apply creates and removes one temporary .osb-fs-probe-* subdirectory here before any other write"}
        external_plan["syncOwner"] = {
            "owner": owner["effective"],
            "from": owner["stored"] if owner["stored"] else "<no config>",
            "configUpdated": str(config) in writes,
            "stateDirectory": str(owner["root"]),
            "marker": str(owner["root"] / state_layout.MARKER_NAME),
            "markerAction": owner["markerAction"]}
        if copy:
            external_plan["ownershipJournalCopy"] = copy
    return {"vault": str(vault), "directories": dirs,
            "configure": configure,
            **({"python": interpreter} if interpreter else {}),
            "pluginReady": None if external else not plugin_errors,
            "pluginDiagnostics": plugin_errors,
            "profileDiffs": profile_diffs,
            "ignoreDiffs": ignore_diffs,
            "configDifferences": config_differences,
            "ignoreDiagnostics": ignore_diagnostics,
            "configStatus": config_status,
            **({"okfVersion": okf_version} if okf_version else {}),
            **external_plan,
            **({"switch": {**switch["switch"], "config": str(config), "replaceOwnershipRecord": replace_record}}
               if switch else {}),
            "observedState": observed.hexdigest(),
            "writes": write_items}


def digest(plan: dict) -> str:
    payload = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()



def _git_ignore_winner(vault: Path, path: str) -> str | None:
    record = _git_ignore_record(vault, path)
    return os.fsdecode(record[2]) if record else None


def _check_path(path: Path, expect_dir: bool):
    """Reject symlinked ancestors and incompatible existing destinations."""
    absolute = path.absolute()
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if current.is_symlink() and not _system_path_alias(current):
            raise ValueError(f"refusing symlinked destination: {current}")
        if current.exists() and current != absolute and not current.is_dir():
            raise ValueError(f"collision: parent is not a directory: {current}")
    if absolute.exists():
        if expect_dir and not absolute.is_dir():
            raise ValueError(f"collision: destination is not a directory: {absolute}")
        if not expect_dir and not absolute.is_file():
            raise ValueError(f"collision: destination is not a regular file: {absolute}")


def _directory_fd(path: Path, created_dirs: list) -> int:
    """Open/create a directory chain without following any user-controlled link."""
    absolute = path.absolute()
    if sys.platform == "darwin" and absolute.parts[:2] == ("/", "var"):
        absolute = Path("/private", *absolute.parts[1:])
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(absolute.anchor, flags)
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        try:
            child_fd = os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            try:
                os.mkdir(part, dir_fd=fd)
            except FileExistsError:
                pass
            else:
                created_dirs.append((os.dup(fd), part, None, current / part))
            child_fd = os.open(part, flags, dir_fd=fd)
            if created_dirs and created_dirs[-1][1] == part and created_dirs[-1][2] is None:
                parent_fd, name, _, created = created_dirs[-1]
                stat = os.fstat(child_fd)
                created_dirs[-1] = (parent_fd, name, (stat.st_dev, stat.st_ino), created)
        os.close(fd)
        fd = child_fd
        current = current / part
    return fd


def _read_at(parent_fd: int, name: str):
    """Read a regular no-follow file and return its bytes and opened identity."""
    # O_NONBLOCK: a FIFO substituted for a file must be refused below, not block the open.
    fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"destination is not a regular file: {name}")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), (info.st_dev, info.st_ino), info
    finally:
        os.close(fd)


def _public_parent_matches(path: Path, identity: tuple[int, int]) -> bool:
    try:
        # lstat on the leaf alone still follows symlinked ancestors. Restore
        # the full destination-chain guard before comparing the pinned inode.
        _check_path(path, True)
        info = path.stat(follow_symlinks=False)
        return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == identity
    except (OSError, ValueError):
        return False


def _failed_checks(result: dict) -> list[str]:
    cleanup = result.get("cleanup") or {}
    return [f"{name}: {check.get('detail')}" for name, check in {**(result.get("checks") or {}), "cleanup": cleanup}.items()
            if check.get("ok") is False]


def _publish_journal(root_fd: int, data: bytes, destination: Path) -> tuple[int, int] | None:
    """Publish ``data`` as the state journal without replacing anything. Its identity when this call created it."""
    temp = f".{JOURNAL_NAME}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o600, dir_fd=root_fd)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            info = os.fstat(fd)
        finally:
            os.close(fd)
        try:
            os.link(temp, JOURNAL_NAME, src_dir_fd=root_fd, dst_dir_fd=root_fd, follow_symlinks=False)
        except FileExistsError:
            if _read_regular(destination, "state journal") != data:
                raise NamedError("ownership-journal-conflict",
                                 f"{destination} appeared with a different ownership journal; nothing was replaced") from None
            return None
        os.fsync(root_fd)
        return info.st_dev, info.st_ino
    finally:
        try:
            os.unlink(temp, dir_fd=root_fd)
        except FileNotFoundError:
            pass


def _external_prelude(plan: dict, created_files: list, replaced_files: list, created_dirs: list) -> dict:
    """Probe, then create the external state layout (marker first), then copy the ownership journal.

    Runs before every other write of the apply, so no ``.vault-meta`` can ever be created in the vault.
    What this call changes goes into the apply's own rollback lists, so the state files get the same parent,
    identity and byte checks as the vault's files.
    """
    vault = Path(plan["vault"])
    owner = plan["syncOwner"]["owner"]
    copy = plan.get("ownershipJournalCopy")
    data = None
    if copy:
        data = _read_regular(Path(copy["source"]), "ownership journal")
        if data is None or hashlib.sha256(data).hexdigest() != copy["sha256"]:
            raise ValueError(f"ownership journal changed since the preview: {copy['source']}")
        existing = _read_regular(Path(copy["destination"]), "state journal")
        if existing is not None and existing != data:
            raise NamedError("ownership-journal-conflict",
                             f"{copy['destination']} already holds a different ownership journal; nothing was changed")
    result = None
    if "filesystemProbe" in plan:
        try:
            result = fs_probe.probe(Path(plan["filesystemProbe"]["directory"]))
        except fs_probe.ProbeError as exc:
            raise NamedError("filesystem-probe-failed", str(exc)) from exc
        if not result.get("allOk"):
            raise NamedError("filesystem-probe-failed", "the filesystem under "
                             f"{plan['filesystemProbe']['directory']} cannot host the package's safe write paths; "
                             "nothing was written. Failed checks: " + "; ".join(_failed_checks(result) or ["(none listed)"]))
    before = state_layout.resolve(vault)
    previous_owner = before.sync_owner if before.external else None
    root = Path(state_layout.external_root(vault))
    previous = _read_regular(root / state_layout.MARKER_NAME, "state marker")
    root_existed = os.path.lexists(root)
    try:
        layout = state_layout.create_external(vault, owner)
    finally:
        # Also after a failure: create_external can raise after it made the folder or published the marker.
        with contextlib.suppress(OSError, ValueError):
            if not root_existed:
                info = os.lstat(root)
                parent_fd = os.open(root.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                created_dirs.append((parent_fd, root.name, (info.st_dev, info.st_ino), root))
            if previous_owner != owner and state_layout.resolve(vault).sync_owner == owner:
                root_fd = state_layout.open_root(state_layout.resolve(vault), create=False)
                try:
                    info = os.fstat(root_fd)
                    marker, identity, _ = _read_at(root_fd, state_layout.MARKER_NAME)
                except (OSError, ValueError):
                    os.close(root_fd)
                    raise
                if previous is None:
                    created_files.append((root_fd, state_layout.MARKER_NAME, identity, marker,
                                          root, (info.st_dev, info.st_ino)))
                else:
                    replaced_files.append((root_fd, state_layout.MARKER_NAME, identity, previous.decode("utf-8"),
                                           marker.decode("utf-8"), 0o600, root, (info.st_dev, info.st_ino)))
    if data is not None:
        root_fd = state_layout.open_root(layout, create=True)
        try:
            identity = _publish_journal(root_fd, data, Path(copy["destination"]))
            if identity:
                info = os.fstat(root_fd)
                created_files.append((os.dup(root_fd), JOURNAL_NAME, identity, data, root, (info.st_dev, info.st_ino)))
        finally:
            os.close(root_fd)
    return {"filesystemProbe": result} if result is not None else {}


def _records_only_undone(data: bytes, published: bytes | None, created_indexes: list, vault: Path) -> bool:
    """Whether every journal entry is unchanged from the published copy, or records an index this run created
    that rollback removed. Any other entry may still own an index that stays."""
    copied = json.loads(published)["entries"] if published else {}
    created = {rel for rel, _, _ in created_indexes}
    return all(copied.get(rel) == entry or (rel in created and not os.path.lexists(vault / rel))
               for rel, entry in json.loads(data)["entries"].items())


def _undo_sync_state(state: dict, journal, created_indexes: list, vault: Path) -> list[str]:
    """Remove the external journal and lock of this run's index sync step.

    ``journal`` is the rollback item of the copy setup published, None without one. A journal that was there
    before and is not that copy is not touched. Nothing is removed while another process holds the ownership
    lock, which stays held through the unlinks. Returns what is left of the two, so the error can name it.
    """
    root_fd, root = state["fd"], state["root"]
    ours = [JOURNAL_NAME] if journal or not state["hadJournal"] else []
    if state["lock"]:
        ours.append(LOCK_NAME)
    lock_fd = held = None
    try:
        info = os.fstat(root_fd)
        if not _public_parent_matches(root, (info.st_dev, info.st_ino)):
            raise ValueError("state directory changed")
        with contextlib.suppress(FileNotFoundError):
            lock_fd = os.open(LOCK_NAME, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                              dir_fd=root_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            opened, public = os.fstat(lock_fd), os.stat(LOCK_NAME, dir_fd=root_fd, follow_symlinks=False)
            held = (opened.st_dev, opened.st_ino)
            if held != (public.st_dev, public.st_ino):
                raise ValueError("ownership lock replaced")
        if JOURNAL_NAME in ours:
            with contextlib.suppress(FileNotFoundError):
                data, identity, _ = _read_at(root_fd, JOURNAL_NAME)
                published = journal[3] if journal else None
                # The untouched copy must still be the same file; one the step stored again is judged by entry.
                if not (identity == journal[2] if data == published else
                        _records_only_undone(data, published, created_indexes, vault)):
                    raise ValueError("ownership journal holds other records")
                os.unlink(JOURNAL_NAME, dir_fd=root_fd)
        if held and held == state["lock"] and not os.fstat(lock_fd).st_size:
            os.unlink(LOCK_NAME, dir_fd=root_fd)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass  # whatever is still there is named below
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    return [str(root / name) for name in ours if os.path.lexists(root / name)]


def apply_plan(plan: dict) -> dict:
    """Apply a reviewed plan.

    One that removes 3.x keys holds the writer locks against unfinished work. A switch back to obsidian-git holds
    them for the vault and its state directories, and plans again under them: anything reviewed that changed since
    refuses.
    """
    vault = Path(plan["vault"])
    switch = plan.get("switch")
    removes = any(f"features.{name}" in plan.get("configDifferences", ()) for name in REMOVED_FLAGS)
    bound = _bound_vaults(vault) if removes else []
    if switch:  # the switch locks this vault itself; a second flock on the same file would never return
        bound = [item for item in bound if not os.path.samefile(item, vault)]
    with _no_unfinished_work(bound) if bound else contextlib.nullcontext():
        if not switch:
            return _apply_plan(plan)
        old = switch["movedFrom"]
        owner_switch.check_unfinished(vault, old, Path(switch["config"]), plan["python"])
        with owner_switch.writer_locks(vault, old):
            current = plan_for(vault, Path(switch["config"]), configure=True, sync_owner="obsidian-git",
                               python=plan["python"], moved_from=old,
                               replace_record=switch["replaceOwnershipRecord"])
            if digest(current) != digest(plan):
                raise NamedError("stale-plan", "something reviewed changed since the preview; nothing was changed. "
                                 "Preview again")
            return _apply_plan(plan)


def _relocate(relocate: dict, vault: Path, created_files: list, created_dirs: list, retired: list) -> None:
    """A moved vault: give its new path the old state's ownership record and marker, then retire the old two.

    The record is published before the marker, so the new path is never live with a partial record.
    """
    old_root, root = Path(relocate["from"]), Path(relocate["to"])
    data = None
    if relocate["journalSha256"]:
        data = _read_regular(old_root / JOURNAL_NAME, "state journal")
        if data is None or hashlib.sha256(data).hexdigest() != relocate["journalSha256"]:
            raise ValueError(f"ownership journal changed since the preview: {old_root / JOURNAL_NAME}")
    existed = os.path.lexists(root)
    state_layout._refuse_symlink_chain(root)
    root_fd = state_layout._open_chain(root, True)
    try:
        info = os.fstat(root_fd)
        if not existed:
            parent_fd = os.open(root.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            created_dirs.append((parent_fd, root.name, (info.st_dev, info.st_ino), root))
        if data is not None:
            identity = _publish_journal(root_fd, data, root / JOURNAL_NAME)
            if identity:
                created_files.append((os.dup(root_fd), JOURNAL_NAME, identity, data, root, (info.st_dev, info.st_ino)))
        if relocate["publishMarker"]:
            state_layout.create_external(vault, relocate["owner"])
            marker, identity, _ = _read_at(root_fd, state_layout.MARKER_NAME)
            created_files.append((os.dup(root_fd), state_layout.MARKER_NAME, identity, marker, root,
                                  (info.st_dev, info.st_ino)))
    finally:
        os.close(root_fd)
    for name, sha in ((JOURNAL_NAME, relocate["journalSha256"]), (state_layout.MARKER_NAME, relocate["markerSha256"])):
        if sha:
            _retire(old_root / name, sha, retired)


def _fsync_published(paths: list, new_directories: list[Path]) -> None:
    """fsync these files, their directories and the parents of the new directories."""
    files = [Path(path) for path in dict.fromkeys(paths) if path and os.path.lexists(path)]
    for path in [*files, *dict.fromkeys(item.parent for item in [*files, *new_directories])]:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _retire(path: Path, sha256: str, retired: list) -> None:
    """Rename a reviewed state file aside; nothing reads it under its new name, and rollback renames it back."""
    parent_fd = state_layout._open_chain(path.parent, False)
    try:
        data, identity, _ = _read_at(parent_fd, path.name)
        if hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(f"state file changed since the preview: {path}")
        target = f"{path.stem}.retired-{sha256[:12]}.json"
        try:
            other, other_identity, _ = _read_at(parent_fd, target)
        except FileNotFoundError:
            other, other_identity = None, None
        if other not in (None, data):
            raise ValueError(f"{path.parent / target} holds other content and was not replaced; move it aside, then "
                             "preview again")
        if other_identity == identity:
            # Two names of one file (a rollback killed between its link and unlink): rename would do nothing.
            os.unlink(path.name, dir_fd=parent_fd)
        else:
            os.rename(path.name, target, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        try:
            os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise OSError(f"state file is still there after it was renamed aside: {path}")
    except BaseException:
        os.close(parent_fd)
        raise
    retired.append((parent_fd, path, target, data))
    os.fsync(parent_fd)


def _apply_plan(plan: dict) -> dict:
    """Apply a reviewed plan, guarding races and rolling back owned creations.

    Returns the extra apply output (the filesystem probe result of an external owner), empty otherwise.
    """
    directories = [Path(value) for value in plan["directories"]]
    writes = [(Path(item["path"]), item["content"], item.get("preimage")) for item in plan["writes"]]
    # Preflight the complete write set before making any changes.
    for directory in directories:
        _check_path(directory, True)
    for target, content, preimage in writes:
        _check_path(target.parent, True)
        _check_path(target, False)
        if target.exists():
            actual = target.read_bytes().decode("utf-8")  # keeps CRLF, as the config preimage does
            if actual != content and (preimage is None or actual != preimage):
                raise ValueError(f"stale or conflicting destination: {target}")
        elif preimage is not None:
            raise ValueError(f"stale or missing replacement destination: {target}")

    created_files = []
    replaced_files = []
    write_checks = {}
    created_indexes = []
    created_dirs = []
    retired = []  # state files a switch renamed aside
    switch = plan.get("switch")
    external = plan.get("syncOwner", {}).get("owner") in EXTERNAL_OWNERS
    sync_state = None  # external journal and lock, noted when the index sync step is reached
    extra = {}
    try:
        if plan.get("configure") and not external and not plan.get("pluginReady"):
            raise ValueError("configuration/profile apply requires Obsidian Git installed and enabled: " + "; ".join(plan.get("pluginDiagnostics", [])))
        if external:
            extra = _external_prelude(plan, created_files, replaced_files, created_dirs)
        if switch and switch["relocate"]:
            _relocate(switch["relocate"], Path(plan["vault"]), created_files, created_dirs, retired)
        for directory in sorted(directories, key=lambda item: len(item.parts)):
            fd = _directory_fd(directory, created_dirs)
            os.close(fd)
        for target, content, preimage in writes:
            parent_fd = _directory_fd(target.parent, created_dirs)
            name = target.name
            try:
                parent_stat = os.fstat(parent_fd)
                parent_identity = (parent_stat.st_dev, parent_stat.st_ino)
                try:
                    existing_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                                          dir_fd=parent_fd)
                except FileNotFoundError:
                    existing_fd = None
                if existing_fd is not None:
                    os.close(existing_fd)
                    original_bytes, original_identity, original_stat = _read_at(parent_fd, name)
                    if original_bytes.decode("utf-8") == content:
                        write_checks[target] = (os.dup(parent_fd), parent_identity,
                                                content.encode("utf-8"), original_identity)
                        continue
                    if preimage is None or original_bytes.decode("utf-8") != preimage:
                        raise ValueError(f"stale or conflicting destination: {target}")
                    public_info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    current_bytes, current_identity, _ = _read_at(parent_fd, name)
                    if ((public_info.st_dev, public_info.st_ino) != original_identity
                            or current_identity != original_identity or current_bytes != original_bytes):
                        raise ValueError(f"destination changed during replacement: {target}")
                    temp_name = f".{name}.bootstrap-{os.getpid()}-{len(replaced_files)}"
                    temp_fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                                      original_stat.st_mode & 0o777, dir_fd=parent_fd)
                    try:
                        with os.fdopen(temp_fd, "w", encoding="utf-8") as stream:
                            stream.write(content)
                        latest_bytes, latest_identity, _ = _read_at(parent_fd, name)
                        latest_public = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                        if (latest_identity != original_identity or latest_bytes != original_bytes
                                or (latest_public.st_dev, latest_public.st_ino) != original_identity):
                            raise ValueError(f"destination changed during replacement: {target}")
                        if not _public_parent_matches(target.parent, parent_identity):
                            raise ValueError(f"destination parent changed during replacement: {target.parent}")
                        os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    finally:
                        try:
                            os.unlink(temp_name, dir_fd=parent_fd)
                        except FileNotFoundError:
                            pass
                    post_bytes, post_identity, _ = _read_at(parent_fd, name)
                    if post_bytes != content.encode("utf-8"):
                        raise ValueError(f"destination changed after replacement: {target}")
                    replaced_files.append((os.dup(parent_fd), name, post_identity,
                                           preimage, content, original_stat.st_mode & 0o777,
                                           target.parent, parent_identity))
                    write_checks[target] = (os.dup(parent_fd), parent_identity,
                                            content.encode("utf-8"), post_identity)
                    continue
                # Written under a temporary name and linked without replacing, so a failed write leaves no
                # partial file behind.
                temp_name = f".{name}.{uuid.uuid4().hex}.tmp"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(temp_name, flags, 0o666, dir_fd=parent_fd)
                try:
                    file_stat = os.fstat(fd)
                    identity = (file_stat.st_dev, file_stat.st_ino)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as stream:
                            stream.write(content)
                    except BaseException:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        raise
                    try:
                        os.link(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                    except FileExistsError as exc:
                        raise ValueError(f"collision appeared during apply: {target}") from exc
                    created_files.append((os.dup(parent_fd), name, identity, content.encode("utf-8"),
                                          target.parent, parent_identity))
                    if target.name.casefold() == "index.md" and target.is_relative_to(Path(plan["vault"]) / "wiki"):
                        created_indexes.append((target.relative_to(Path(plan["vault"])).as_posix(), identity,
                                                content.encode("utf-8")))
                finally:
                    try:
                        os.unlink(temp_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                write_checks[target] = (os.dup(parent_fd), parent_identity,
                                        content.encode("utf-8"), identity)
            finally:
                os.close(parent_fd)
        for target, _, _ in writes:
            pinned_fd, parent_identity, expected_content, expected_identity = write_checks[target]
            if not _public_parent_matches(target.parent, parent_identity):
                raise ValueError(f"destination parent changed during apply: {target.parent}")
            current_bytes, current_identity, _ = _read_at(pinned_fd, target.name)
            public_info = os.stat(target.name, dir_fd=pinned_fd, follow_symlinks=False)
            target_info = target.stat(follow_symlinks=False)
            if (current_bytes != expected_content or current_identity != expected_identity
                    or (public_info.st_dev, public_info.st_ino) != expected_identity
                    or (target_info.st_dev, target_info.st_ino) != expected_identity
                    or not _public_parent_matches(target.parent, parent_identity)):
                raise ValueError(f"destination changed during apply: {target}")
        if switch:
            owner_switch.verify_exclusions(Path(plan["vault"]))
            # The owner marker goes last: until then config and marker disagree and every writer refuses.
            # Before it does, what replaces the state is made durable, so a power loss cannot lose both.
            records = switch["ownershipRecord"]
            _fsync_published([switch["config"], records["destination"]["path"], records.get("backup"),
                              *(item["path"] for item in plan["writes"])], [item[3] for item in created_dirs])
            root = Path(switch["stateDirectory"])
            record = switch["ownershipRecord"]["source"]
            relocated = switch["relocate"] or {}
            if str(root / JOURNAL_NAME) in switch["retire"]:
                _retire(root / JOURNAL_NAME, relocated.get("journalSha256") or record["sha256"], retired)
            if str(root / state_layout.MARKER_NAME) in switch["retire"]:
                marker = switch["markerSha256"] or hashlib.sha256(_read_regular(
                    root / state_layout.MARKER_NAME, "state marker")).hexdigest()
                _retire(root / state_layout.MARKER_NAME, marker, retired)
        if not plan.get("configure"):
            if external:
                layout = state_layout.resolve(Path(plan["vault"]))
                root = Path(state_layout.external_root(plan["vault"]))
                # Refuses when the marker has gone: the sync step would then write its state into the vault.
                sync_state = {"root": root, "fd": state_layout.open_root(layout, create=False), "lock": None,
                              "hadJournal": os.path.lexists(root / JOURNAL_NAME)}
                # Create a missing lock here, so rollback knows which file is this run's to remove.
                with contextlib.suppress(FileExistsError):
                    fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                                 0o600, dir_fd=sync_state["fd"])
                    info = os.fstat(fd)
                    sync_state["lock"] = (info.st_dev, info.st_ino)
                    os.close(fd)
            result = subprocess.run([sys.executable, str(MIDDLEWARE / "sync.py"), plan["vault"], "--no-adopt"],
                                    text=True, capture_output=True, check=False)
            if result.returncode:
                raise ValueError("index synchronization failed: " + _sync_reason(result))
            for rel, identity, content in created_indexes:
                record_created(plan["vault"], rel, identity, content)
    except (OSError, ValueError) as exc:
        # Undo only what is still exactly what this run wrote. An item that cannot be undone, for example because
        # someone changed or substituted it meanwhile, is left as it is and named; it never stops the others.
        left = []
        # First the retired state files, so the marker is back before the config is restored.
        for parent_fd, path, target, data in reversed(retired):
            try:
                current, identity, _ = _read_at(parent_fd, target)
                if current == data:
                    try:
                        os.link(target, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                    except FileExistsError:
                        if _read_at(parent_fd, path.name)[1] != identity:
                            raise
                    os.unlink(target, dir_fd=parent_fd)
                    continue
            except (OSError, ValueError):
                pass
            left.append(str(path))
        for parent_fd, name, identity, old_content, new_content, old_mode, parent_path, parent_identity in reversed(replaced_files):
            try:
                if _public_parent_matches(parent_path, parent_identity):
                    current, current_identity, _ = _read_at(parent_fd, name)
                    if current_identity == identity and current == new_content.encode("utf-8"):
                        rollback_name = f".{name}.rollback-{os.getpid()}"
                        fd = os.open(rollback_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), old_mode, dir_fd=parent_fd)
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                                stream.write(old_content)
                            # The temp write can take time. Revalidate the target
                            # and its public parent immediately before restoration.
                            latest_bytes, latest_identity, _ = _read_at(parent_fd, name)
                            latest_public = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                            if (latest_identity == identity and latest_bytes == new_content.encode("utf-8")
                                    and (latest_public.st_dev, latest_public.st_ino) == identity
                                    and _public_parent_matches(parent_path, parent_identity)):
                                os.replace(rollback_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                                continue
                        finally:
                            try:
                                os.unlink(rollback_name, dir_fd=parent_fd)
                            except FileNotFoundError:
                                pass
            except (OSError, ValueError):
                pass
            left.append(str(parent_path / name))
        journal = None  # the published copy, undone together with the lock below once the indexes are gone
        for item in reversed(created_files):
            parent_fd, name, identity, expected_content, parent_path, parent_identity = item
            if sync_state and name == JOURNAL_NAME and parent_path == sync_state["root"]:
                journal = item
                continue
            try:
                os.stat(name, dir_fd=parent_fd, follow_symlinks=False)  # it may be gone already
                if _public_parent_matches(parent_path, parent_identity):
                    current, current_identity, _ = _read_at(parent_fd, name)
                    if current_identity == identity and current == expected_content:
                        os.unlink(name, dir_fd=parent_fd)
                        continue
            except FileNotFoundError:
                continue  # already gone
            except (OSError, ValueError):
                pass
            left.append(str(parent_path / name))
        if sync_state:
            left += _undo_sync_state(sync_state, journal, created_indexes, Path(plan["vault"]))
        for parent_fd, name, identity, path in reversed(created_dirs):
            try:
                stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if identity is not None and (stat.st_dev, stat.st_ino) == identity:
                    os.rmdir(name, dir_fd=parent_fd)
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if not any(Path(item).is_relative_to(path) for item in left):  # a named path already explains it
                left.append(str(path))
        if not left:
            raise
        error = ValueError(f"{exc}; rollback left these paths as they are, because they are no longer what setup "
                           f"wrote or could not be removed: {', '.join(left)}")
        if hasattr(exc, "code"):
            error.code = exc.code
        raise error from exc
    finally:
        for parent_fd, _, _, _, _, _, _, _ in replaced_files:
            os.close(parent_fd)
        for parent_fd, _, _, _, _, _ in created_files:
            os.close(parent_fd)
        for parent_fd, _, _, _ in created_dirs:
            os.close(parent_fd)
        for pinned_fd, _, _, _ in write_checks.values():
            os.close(pinned_fd)
        if sync_state:
            os.close(sync_state["fd"])
        for parent_fd, _, _, _ in retired:
            os.close(parent_fd)
    return extra


def public_preview(plan: dict, config: Path) -> dict:
    """Return the reviewable preview body; private contents stay bound to the plan hash."""
    public_plan = dict(plan)
    record = (plan.get("switch") or {}).get("ownershipRecord", {})
    records = {record.get("backup"), record.get("destination", {}).get("path")}
    safe_writes = []
    for write in plan["writes"]:
        shown = dict(write)
        if (Path(write["path"]) == config or Path(write["path"]).name == "data.json" or write["path"] in records
                or (Path(write["path"]) == Path(plan["vault"]) / ".gitignore" and "preimage" in write)):
            shown.pop("content", None)
            shown.pop("preimage", None)
            shown["privateContentBoundToPlanHash"] = True
        safe_writes.append(shown)
    public_plan["writes"] = safe_writes
    return public_plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path, help="existing vault directory")
    parser.add_argument("--apply", action="store_true", help="apply after confirming the preview hash")
    parser.add_argument("--confirm", help="SHA-256 plan hash shown by preview")
    parser.add_argument("--configure", action="store_true", help="explicitly review/migrate integration config and Obsidian Git settings")
    parser.add_argument("--sync-owner", choices=SYNC_OWNERS, help="who syncs the vault: obsidian-git (state in the vault), external or none (state outside it; "
                        "apply probes the filesystem first). Required when --configure creates a new config; an existing config keeps its value")
    parser.add_argument("--moved-from", help="switching back to obsidian-git after moving the vault: its previous path")
    parser.add_argument("--replace-ownership-record", action="store_true",
                        help="switching back to obsidian-git: replace the vault's differing ownership record (backed up)")
    parser.add_argument("--python", help="with --configure: the interpreter to save as the config's `python` "
                        "(default: the saved one, else the one running this)")
    args = parser.parse_args()
    vault = args.vault.expanduser().resolve()
    try:
        config = config_path(vault if args.configure else None)
        require_sync_owner(config, args.configure, args.sync_owner, vault)
        plan = plan_for(vault, config, configure=args.configure, sync_owner=args.sync_owner, python=args.python,
                        moved_from=args.moved_from, replace_record=args.replace_ownership_record)
    except (ProfileError, OSError, ValueError) as exc:
        print(f"bootstrap-vault: {exc}", file=sys.stderr)
        return 1
    plan_hash = digest(plan)
    if not args.apply:
        print(json.dumps({"planHash": plan_hash, **public_preview(plan, config)}, indent=2))
        return 0
    if args.confirm != plan_hash:
        print(f"bootstrap-vault: stale or unconfirmed plan; preview again (hash {plan_hash})", file=sys.stderr)
        return 1
    try:
        extra = apply_plan(plan)
    except (OSError, ValueError) as exc:
        print(f"bootstrap-vault: {exc}", file=sys.stderr)
        return 1
    print(f"Applied bootstrap plan {plan_hash}")
    if extra:
        print(json.dumps(extra, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
