#!/usr/bin/env python3
"""Checks and plan for ``setup --configure --sync-owner obsidian-git`` on a vault with external state.

Only package state moves: the ownership record goes back to where ``ownership.py`` keeps it for a Git vault, and
the owner marker is retired last. Git is only queried. ``bootstrap-vault.py`` publishes the writes.
"""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

from module_loading import load_source
from wiki_lifecycle import (GIT_SCOPES, _git_ignore_record, git_worktree, locked, secure_dir, visible_outputs)
from config_contract import (DEFAULT_PROFILE, EXTERNAL_SYNC_OWNERS as EXTERNAL_OWNERS, PROFILE_NAME, env_prefix,
                             load_config, profile_config_path, selection_env, sync_settings, user_config_dir,
                             with_expanded_vault)
import drive_hygiene

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw"))
from ownership import JOURNAL_NAME, LOCK_NAME, journal_location
import state_layout

MAX_JOURNAL_BYTES = 64 * 1024 * 1024
# macOS File Provider roots (Google Drive, Dropbox, OneDrive, Box, iCloud Drive), below $HOME.
CLOUD_ROOTS = ("Library/CloudStorage", "Library/Mobile Documents")
RECORD_NAMES = (f".vault-meta/{JOURNAL_NAME}", f".vault-meta/{LOCK_NAME}")
DERIVED = (".vault-meta/retrieval", ".vault-meta/lifecycle", *RECORD_NAMES)


class NamedError(ValueError):
    """A refusal with a stable code (``<code>: <message>``); the CLI reports the code separately."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


def _read_regular(path: Path, label: str) -> bytes | None:
    """Bytes of a regular, non-symlink file; None when absent. Anything else is refused."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} is not a regular file (symlinks are refused): {path}")
    if info.st_size > MAX_JOURNAL_BYTES:
        raise ValueError(f"{label} is too large to copy: {path}")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{label} is not a regular file: {path}")
        chunks = []
        while chunk := os.read(fd, 1 << 20):
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _old_root(old: str) -> Path:
    """The state directory of the path text the vault had; that path may lead elsewhere by now."""
    return state_layout._root_for(old)


def _marker(vault: Path | str, old: bool = False) -> tuple[str, bytes] | None:
    """``(owner, bytes)`` of the validated marker of ``vault``'s path, None without one."""
    real = str(vault) if old else state_layout.vault_realpath(vault)
    root = _old_root(real)
    value = state_layout._read_marker(root, real)
    if value is None:
        return None
    return value["syncOwner"], _read_regular(root / state_layout.MARKER_NAME, "state marker")


def _recorded_here(vault: Path, root: Path) -> bool:
    """Whether an index that ``root`` records is in this vault unchanged: the evidence that the vault was moved.

    The record a switch renamed aside counts too, so an interrupted switch can be resumed.
    """
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return False
    for name in names:
        if name != JOURNAL_NAME and not (name.startswith("okf-index-ownership.retired-") and name.endswith(".json")):
            continue
        try:
            for relative, entry in json.loads(_read_regular(root / name, "state journal"))["entries"].items():
                if not relative.startswith("wiki/") or ".." in relative.split("/"):
                    continue
                data = _read_regular(vault / relative, "index")
                if data is not None and _sha(data) == entry["after"]:
                    return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def moved_source(vault: Path, configured: str | None, moved_from: str | None) -> str | None:
    """The path this vault had before it was moved, or None.

    It comes from ``--moved-from``, else from a config ``vaultPath`` that no longer exists; never from the other
    state directories. Without ``--moved-from`` a path with no state is not treated as a move, and state is taken
    over only if an index it records is here: a missing path may just be unmounted. ``--moved-from`` may name a
    path that now leads to this vault (a symlink, or a change of case) when its own state folder has a marker.
    """
    if moved_from is None:
        if not isinstance(configured, str) or not configured.strip():
            return None
        try:
            os.lstat(os.path.expanduser(configured))
            return None
        except FileNotFoundError:
            pass
    raw = os.path.abspath(os.path.expanduser(moved_from if moved_from is not None else configured))
    old = os.path.join(os.path.realpath(os.path.dirname(raw)), os.path.basename(raw))
    # The marker is keyed by the path's text at the time, which a parent that became a symlink no longer shows.
    old = next((path for path in (old, raw) if path != str(vault) and _marker(path, old=True)), old)
    try:
        same = old == str(vault) or os.path.samefile(old, vault)
    except (FileNotFoundError, NotADirectoryError):
        same = False
    if same:
        if moved_from is None:
            return None
        if old == str(vault) or not _marker(old, old=True):
            raise NamedError("moved-from-invalid", f"--moved-from {old} is this vault; omit it")
        return old
    for name in ("wiki", ".obsidian"):
        try:
            os.lstat(os.path.join(old, name))
        except (FileNotFoundError, NotADirectoryError):
            continue
        raise NamedError("moved-from-still-exists", f"{old} still holds a vault ({name} exists), so {vault} is a copy, "
                         "not a moved vault; nothing was changed")
    root = _old_root(old)
    if _marker(old, old=True) is None and _marker(vault) is None:
        if moved_from is None:
            return None
        raise NamedError("moved-from-no-state", f"neither {old} nor {vault} has an owner marker "
                         f"({root / state_layout.MARKER_NAME} does not exist); nothing was changed")
    if (moved_from is None and (_marker(old, old=True) or os.path.lexists(root / JOURNAL_NAME))
            and not _recorded_here(vault, root)):
        raise NamedError("moved-from-unproven", f"the configured vault path {old} does not exist and no index recorded "
                         f"for it is unchanged in {vault}, so it may only be unmounted, not moved; nothing was changed. "
                         f"Mount it, or if the vault really was moved here, preview again with --moved-from {old}")
    return old


def _cloud_root(path: str) -> str | None:
    real = os.path.realpath(path)
    for name in CLOUD_ROOTS:
        root = os.path.realpath(os.path.join(os.path.expanduser("~"), name))
        if real.casefold() == root.casefold() or real.casefold().startswith(root.casefold() + os.sep):
            return root
        # The same folder may have a second path that is no symlink (a macOS firmlink), so compare folders too.
        for folder in (Path(real), *Path(real).parents):
            try:
                if os.path.samefile(folder, root):
                    return root
            except OSError:
                pass
    return None


def check_repository(vault: Path) -> list[str]:
    """Require a Git worktree outside every cloud folder that can be recognized. Returns the checked real paths."""
    if git_worktree(vault) is None:
        raise NamedError("git-worktree-required", f"{vault} is not in a Git worktree. Create the repository yourself "
                         "(for example `git init` there, then commit), and preview again; setup never runs it")
    paths = [str(vault)]
    for option in ("--absolute-git-dir", "--git-common-dir"):
        result = subprocess.run(["git", "-C", str(vault), "rev-parse", option], capture_output=True, check=False)
        if result.returncode:
            raise OSError(f"git rev-parse {option} failed for {vault}")
        paths.append(os.path.realpath(os.path.join(vault, os.fsdecode(result.stdout.removesuffix(b"\n")))))
    for path in paths:
        if root := _cloud_root(path):
            raise NamedError("vault-in-cloud-folder", f"{path} is inside the cloud-synced folder {root}; move the vault "
                             "and its repository outside it before switching to obsidian-git")
    # An online-only placeholder exists only in a cloud-synced folder, wherever that is (lstat only, macOS).
    dataless = getattr(os.lstat(vault), "st_flags", 0) & drive_hygiene.SF_DATALESS
    if dataless or (drive_hygiene.online_only_pages(vault) or {}).get("count"):
        raise NamedError("vault-in-cloud-folder", f"{vault} holds online-only files, so a cloud drive syncs it; move "
                         "the vault outside the cloud folder before switching to obsidian-git")
    return sorted(set(paths))


def check_derived_state(vault: Path) -> None:
    """Refuse tracked package state, and a negation rule that the ignore lines setup adds cannot override."""
    tracked = subprocess.run(["git", "-C", str(vault), "ls-files", "-z", "--", *DERIVED], capture_output=True, check=False)
    if tracked.returncode:
        raise OSError("git ls-files failed while checking derived state")
    if tracked.stdout:
        names = ", ".join(os.fsdecode(name) for name in tracked.stdout.split(b"\0")[:5] if name)
        raise NamedError("derived-state-tracked", f"Git tracks package state ({names}); untrack it yourself "
                         "(`git rm --cached`, then commit), and preview again")
    for probe in (".vault-meta/retrieval/", ".vault-meta/lifecycle/", *RECORD_NAMES):
        record = _git_ignore_record(vault, probe)
        if record and record[2].startswith(b"!") and b".vault-meta" in record[0]:
            raise NamedError("cache-exclusions-ineffective", f"{os.fsdecode(record[0])} re-includes {probe} "
                             f"({os.fsdecode(record[2])}); remove that rule and preview again")


def verify_exclusions(vault: Path) -> None:
    """After ``.gitignore`` is written: every derived file must really be ignored."""
    visible = [path for label in GIT_SCOPES for path in visible_outputs(vault, label)]
    for name in RECORD_NAMES:
        record = _git_ignore_record(vault, name)
        if not record or not record[2] or record[2].startswith(b"!"):
            visible.append(name)
    if visible:
        raise NamedError("cache-exclusions-ineffective", "these package files are still not ignored by Git: "
                         f"{', '.join(visible[:5])}; fix the ignore rules and preview again")


def _holds_state(path: Path) -> bool:
    """False for lock files, temporary files and folders holding only those: writer_locks creates some itself."""
    if path.is_dir() and not path.is_symlink():
        return any(_holds_state(child) for child in path.iterdir())
    return not path.name.endswith((".lock", ".tmp"))


def lifecycle_directories(vault: Path, old: str | None) -> list[Path]:
    """Every place that can hold unfinished work: both state directories (old and new path) and ``.vault-meta``."""
    roots = [state_layout.external_root(vault)] + ([_old_root(old)] if old else [])
    return [root / "lifecycle" for root in roots] + [vault / ".vault-meta" / "lifecycle"]


def _journal_value(path: Path) -> dict | None:
    data = _read_regular(path, "lifecycle state")
    if data is None:
        return None
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError(f"{path} is not a JSON object")
    return value


def _command(config: Path, argv: list) -> str:
    return "`" + env_prefix(selection_env(config)) + shlex.join(map(str, argv)) + "`"


def _finish_at_old_path(vault: Path, old: str, life: Path, config: Path, interpreter: str) -> str:
    """The steps for unfinished work of a moved vault: its journals name the old path, so it is finished there."""
    scripts = Path(__file__).resolve().parent
    steps, back = [], str(vault)
    if os.path.islink(old):
        steps.append(["rm", old])
    elif os.path.lexists(old):  # the same folder under another case of its name
        back = f"{vault}.moving"
        steps.append(["mv", vault, back])
    steps.append(["mv", back, old])
    owners = set()
    for entry in ((_journal_value(life / "state.json") or {}).get("pending") or {}).values():
        owners.update(":".join(owner.split(":")[:2]) for owner in entry.get("captures", {}))
    if (_journal_value(life / "state.json") or {}).get("pending") != {}:
        finalize = [interpreter, scripts / "wiki_lifecycle.py", "finalize", "--vault", old, "--middleware",
                    scripts.parent / "skills/wiki/scripts/okf_mw"]
        steps.extend([*finalize, "--recover-owner", owner, "--recover-children"] for owner in sorted(owners))
        if not owners:
            steps.append(finalize)
    batches = life / "batches"
    for name in sorted(os.listdir(batches)) if os.path.lexists(batches) else ():
        if name.endswith(".json") and (_journal_value(batches / name) or {}).get("phase") not in {"complete",
                                                                                                "rolled-back"}:
            steps.append([interpreter, scripts / "obsidian-second-brain.py", "batch-recover", "--vault", old,
                          "--batch-id", name.removesuffix(".json")])
    steps.append(["mv", old, vault])
    return (f"That work names {old}, so finish it there: run " + ", then ".join(_command(config, step) for step in steps)
            + " (use batch-rollback where batch-recover says the config changed), then preview again")


def check_unfinished(vault: Path, old: str | None, config: Path, interpreter: str) -> None:
    """Refuse unfinished batches or lifecycle updates anywhere, and finished ones recorded for another vault path.

    ``obsidian-git`` reads ``.vault-meta`` again, so state left there (or in it, by a vault that was moved) for
    another path would stop every later lifecycle run. A search index retry counts only where the current layout
    reads it: elsewhere it is about a cache that is not carried over.
    """
    batch = load_source("owner_switch_wiki_batch", str(Path(__file__).with_name("wiki_batch.py")))
    local = vault / ".vault-meta" / "lifecycle"
    current = state_layout.external_root(vault) / "lifecycle" if _marker(vault) else None
    for life in lifecycle_directories(vault, old):
        if not os.path.lexists(life):
            continue
        found, recorded = [], set()
        try:
            if not stat.S_ISDIR(os.lstat(life).st_mode):
                raise ValueError(f"{life} is not a directory")
            state = _journal_value(life / "state.json")
            if state is not None:
                recorded.add(state.get("vault"))
                if state.get("pending") != {}:
                    found.append("an unfinished lifecycle update")
                if state.get("retrieval") and life == current:
                    found.append("a pending retrieval retry")
            batches = life / "batches"
            for name in sorted(os.listdir(batches)) if os.path.lexists(batches) else ():
                if name == "writer.lock" or batch.TEMPORARY_NAME.fullmatch(name):
                    continue
                journal = _journal_value(batches / name) if name.endswith(".json") else None
                if journal is None or journal.get("phase") not in {"complete", "rolled-back"}:
                    found.append(f"an unfinished page batch ({name})")
                else:
                    recorded.add(journal.get("vault"))
        except (OSError, ValueError) as exc:
            found.append(f"unreadable state ({exc})")
        if found:
            if found == ["a pending retrieval retry"]:
                build = [interpreter, Path(__file__).resolve().with_name("obsidian-second-brain.py"), "build",
                         "--vault", vault]
                advice = f"Rebuild the search index with {_command(config, build)}, then preview again"
            elif old and life == _old_root(old) / "lifecycle" and not any("unreadable" in item for item in found):
                advice = _finish_at_old_path(vault, old, life, config, interpreter)
            else:
                advice = "Finish or recover it with the release that started it (`doctor --json` lists it), then preview again"
            raise NamedError("unfinished-work", f"{life} has {' and '.join(found[:5])}; nothing was changed. {advice}")
        if life == local and recorded - {str(vault)}:
            raise NamedError("stale-vault-state", f"{life} records another vault path "
                             f"({', '.join(sorted(map(str, recorded - {str(vault)})))}); move that directory aside, "
                             "then preview again")


@contextlib.contextmanager
def writer_locks(vault: Path, old: str | None):
    """Hold batch apply's and the lifecycle's locks, then the state journal locks.

    The state directories' lock folders are made first: a writer could otherwise create one and take a lock nobody
    holds. Nothing is made in the vault, so a lock under ``.vault-meta`` is held only where its folder exists (no
    writer uses it before the marker is retired).
    """
    with contextlib.ExitStack() as held:
        lifecycle = lifecycle_directories(vault, old)
        for life in lifecycle[:-1]:  # the last one is in the vault
            os.close(secure_dir(life / "batches", create=True))
        for life in lifecycle:
            if os.path.isdir(life / "batches"):
                held.enter_context(locked(life / "batches/writer.lock"))
            if os.path.isdir(life):
                held.enter_context(locked(life / "finalize.lock"))
        for life in lifecycle[:-1]:
            root = life.parent
            if os.path.isdir(root):
                fd = os.open(root / LOCK_NAME, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                held.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
        yield


def _record(path: Path, data: bytes | None) -> dict:
    """One ownership record as the preview shows it."""
    if data is None:
        return {"path": str(path), "sha256": None}
    try:
        entries = json.loads(data.decode("utf-8"))["entries"]
        if not isinstance(entries, dict):
            raise ValueError("entries")
    except (UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise NamedError("ownership-record-invalid", f"{path} is not an ownership record; it was not changed") from exc
    return {"path": str(path), "sha256": _sha(data), "bytes": len(data), "entries": sorted(entries)}


def _other_configs(vault: Path, selected: Path, old: str | None) -> list[str]:
    """Warnings for the default config and the profiles that also select this vault with an external owner."""
    directory = user_config_dir() / "profiles"
    try:
        names = sorted(name[:-len(".json")] for name in os.listdir(directory) if name.endswith(".json"))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        return [f"cannot list {directory} ({exc}); check the other profiles' sync.owner yourself"]
    warnings = []
    for path in [profile_config_path(DEFAULT_PROFILE), *(directory / f"{name}.json" for name in names
                                                         if PROFILE_NAME.fullmatch(name))]:
        if os.path.realpath(path) == os.path.realpath(selected):
            continue
        value, _ = load_config(path, for_guard=True)
        configured = (with_expanded_vault(value) or {}).get("vaultPath")
        if not isinstance(configured, str) or not configured.strip():
            continue
        real = os.path.realpath(configured)
        owner = sync_settings(value)["owner"]
        if real in {str(vault), old} and owner in EXTERNAL_OWNERS:
            warnings.append(f"{path} also selects this vault with sync.owner \"{owner}\"; change it to obsidian-git "
                            "too, or writes made with it are refused")
    return warnings


def _refuse_half_saved(directory: Path) -> None:
    """Refuse a folder whose record was renamed to its backup name by a write that never finished."""
    record = directory / JOURNAL_NAME
    if os.path.lexists(record):
        return
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return
    backups = sorted((directory / name for name in names
                      if name.startswith(f".{JOURNAL_NAME}.") and name.endswith(".old")),
                     key=lambda path: os.lstat(path).st_mtime_ns, reverse=True)
    if backups:
        raise NamedError("ownership-record-interrupted", f"{directory} has no {JOURNAL_NAME}, but holds a record that "
                         f"was being saved: {', '.join(path.name for path in backups)}; nothing was changed. Restore "
                         f"the newest with `{shlex.join(['mv', str(backups[0]), str(record)])}`, then preview again")


def switch_plan(vault: Path, config: Path, *, stored: str | None, old: str | None, replace: bool,
                interpreter: str) -> dict:
    """The checks of a switch and what it moves. Reads only; Git is only queried.

    Returns ``switch`` (the reviewed preview block, bound to the plan hash), ``writes`` (the backup and the ownership
    record, in that order) and ``directories``.
    """
    checked = check_repository(vault)
    check_derived_state(vault)
    check_unfinished(vault, old, config, interpreter)
    root = state_layout.external_root(vault)
    new_marker = _marker(vault)
    old_root = _old_root(old) if old else None
    old_marker = _marker(old, old=True) if old else None

    source_path, source = root / JOURNAL_NAME, _read_regular(root / JOURNAL_NAME, "state journal")
    relocate, old_journal = None, None
    if old:
        old_journal = _read_regular(old_root / JOURNAL_NAME, "state journal")
        if new_marker and old_marker and new_marker[0] != old_marker[0]:
            raise NamedError("moved-state-conflict", f"{root} records sync owner {new_marker[0]} but {old_root} records "
                             f"{old_marker[0]}; nothing was changed. Keep the right state directory only")
        if source is not None and old_journal is not None and source != old_journal:
            previous = old_root / JOURNAL_NAME
            aside = shlex.join(["mv", str(previous), f"{previous}.aside"])
            raise NamedError("moved-state-conflict", f"{source_path} and {previous} are different ownership records; "
                             f"nothing was changed. The one at this path was written after the move, so keep it: run "
                             f"`{aside}`, then preview again. (If the old path's record is the right one, move "
                             f"{source_path} aside instead.)")
        if old_marker or old_journal is not None:
            relocate = {"from": str(old_root), "to": str(root), "publishMarker": new_marker is None,
                        "owner": (new_marker or old_marker)[0],
                        "journalSha256": _sha(old_journal) if old_journal is not None else None,
                        "markerSha256": _sha(old_marker[1]) if old_marker else None}
        if source is None and old_journal is not None:
            source_path, source = old_root / JOURNAL_NAME, old_journal

    meta = vault / ".vault-meta"
    if os.path.islink(meta):
        raise ValueError(f"refusing symlinked vault path: {meta}")
    destination = journal_location(vault)
    if destination is None:
        raise OSError(f"cannot locate the ownership record of {vault}")
    existing = _read_regular(destination, "ownership journal")
    writes, directories, backup = [], [], None
    if source is None:
        action = "none"
    elif existing is None:
        action = "copy"
    elif existing == source:
        action = "identical"
    else:
        action = "replace"
    # A rerun of an interrupted switch repeats its command, with the flag, after the record was already replaced.
    resumed = stored == "obsidian-git" and (new_marker or old_marker) is not None
    # After an interruption the state record is retired, not lost, once the vault has its own.
    states = [state for state in (root, *([old_root] if old else []))
              if not (resumed and existing is not None and any(state.glob("okf-index-ownership.retired-*.json")))]
    for directory in [*states, destination.parent]:
        _refuse_half_saved(directory)
    if replace and action != "replace" and not resumed:
        raise NamedError("ownership-replace-not-applicable", "--replace-ownership-record was given, but the vault has "
                         "no ownership record that differs from the one to copy")
    shown = {"source": _record(source_path, source), "destination": _record(destination, existing), "action": action}
    if action == "replace":
        if not replace:
            raise NamedError("ownership-journal-conflict", f"{destination} (sha256 {shown['destination']['sha256']}, "
                             f"{len(shown['destination']['entries'])} entries: "
                             f"{', '.join(shown['destination']['entries'][:10])}) differs from {source_path} (sha256 "
                             f"{shown['source']['sha256']}, {len(shown['source']['entries'])} entries: "
                             f"{', '.join(shown['source']['entries'][:10])}); neither was changed. To replace the "
                             "first with the second (a backup is kept), preview again with --replace-ownership-record")
        backup = root / f"okf-index-ownership.replaced-{_sha(existing)[:12]}.json"
        if _read_regular(backup, "record backup") != existing:  # an interrupted switch may have written it
            writes.append({"path": str(backup), "content": existing.decode("utf-8")})
        shown["backup"] = str(backup)
    if action in {"copy", "replace"}:
        writes.append({"path": str(destination), "content": source.decode("utf-8"),
                       **({"preimage": existing.decode("utf-8")} if existing is not None else {})})
        if destination.parent == meta and not meta.exists():
            directories.append(str(meta))

    retire = []
    if source is not None and source_path == root / JOURNAL_NAME or (relocate and relocate["journalSha256"]):
        retire.append(str(root / JOURNAL_NAME))
    if new_marker or relocate:
        retire.append(str(root / state_layout.MARKER_NAME))
    try:
        kept = sorted(name for name in os.listdir(root)
                      if name not in {JOURNAL_NAME, state_layout.MARKER_NAME} and _holds_state(root / name))
    except FileNotFoundError:
        kept = []
    build = [interpreter, str(Path(__file__).resolve().with_name("obsidian-second-brain.py")), "build",
             "--vault", str(vault)]
    info = os.stat(vault)
    switch = {
        "from": (new_marker or old_marker or (stored, None))[0],
        "to": "obsidian-git",
        "vaultIdentity": [info.st_dev, info.st_ino],
        "checkedPaths": checked,
        "movedFrom": old,
        "relocate": relocate,
        "stateDirectory": str(root),
        "markerSha256": _sha(new_marker[1]) if new_marker else None,
        "ownershipRecord": shown,
        "retire": retire,
        "kept": kept,
        "keptNote": "batch history, checkpoints and caches stay in the state directory; obsidian-git mode does not "
                    "read them and setup deletes nothing else",
        "searchIndex": "caches are not copied; after applying, rebuild the search index with: "
                       + env_prefix(selection_env(config)) + shlex.join(build),
        "warnings": ["Not every synced folder can be recognized: only ~/Library/CloudStorage, ~/Library/Mobile "
                     "Documents and online-only files are. Make sure nothing else syncs this vault (for example iCloud "
                     "Desktop & Documents, or a Drive or Dropbox mirror folder).",
                     *_other_configs(vault, config, old)],
    }
    if git_worktree(vault) != vault.resolve():
        switch["warnings"].append(
            "the vault is below its repository root, so doctor will report the workflow as blocked with "
            "vault-not-git-worktree (no Git repository at the vault root), although writes through the package keep "
            "working. Doctor stays that way until the vault is the repository root")
    if source is None and existing is None and any((vault / "wiki").rglob("index.md")):
        switch["warnings"].append(
            "no ownership record was found, although the wiki has index pages: the package will not treat them as its "
            "own (see index-adopt). If this vault was moved, preview again with --moved-from <previous path>")
    if old and (old_marker or old_journal is not None) and not _recorded_here(vault, old_root):
        switch["warnings"].append(f"no index recorded for {old} was found unchanged in {vault}; check that this really "
                                  "is that vault, moved")
    return {"switch": switch, "writes": writes, "directories": directories}
