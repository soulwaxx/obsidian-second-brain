#!/usr/bin/env python3
"""Small durable lifecycle state machine for the single Obsidian wiki writer."""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import stat
import string
import time

from bm25_history import GIT_PROBES as HISTORY_GIT_PROBES
from drive_hygiene import conflict_copy_pages


class LifecycleError(RuntimeError):
    pass


def canonical(p: Path) -> Path:
    try:
        return p.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise LifecycleError(f"unsafe path resolution: {p}") from exc


def secure_dir(path: Path, create: bool = False) -> int:
    """Open every directory component without following symlinks."""
    path = path.absolute()
    fd = os.open(path.anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def state_layout_module():
    """okf_mw/state_layout.py (the one resolver of where package state lives), or None when it is not installed."""
    try:
        from config_contract import load_state_layout
    except ImportError:
        return None
    return load_state_layout()


def state_layout(vault: Path):
    """The vault's resolved state layout, or None for the unchanged ``.vault-meta`` layout without the module."""
    module = state_layout_module()
    if module is None:
        return None
    try:
        # An unsafe state root reads as "no marker": obsidian-git never depends on it, and the agreement check
        # (config_contract.state_agreement, run before any write) refuses it for external/none.
        return module.resolve(vault, tolerate_unsafe_root=True)
    except module.StateLayoutError as exc:
        raise LifecycleError(str(exc)) from exc


def state_external(vault: Path) -> bool:
    """True when this vault keeps its state outside the vault; every Git-based gate is then bypassed."""
    resolved = state_layout(vault)
    return resolved is not None and resolved.external


def layout(vault: Path, create: bool) -> tuple[Path, Path, Path]:
    vault = vault.resolve(strict=True)
    resolved = state_layout(vault)
    life = resolved.lifecycle if resolved is not None else vault / ".vault-meta" / "lifecycle"
    if not create and not life.exists() and not life.is_symlink():
        return life, life / "state.json", life / "finalize.lock"
    try:
        fd = secure_dir(life, create=create)
    except OSError as exc:
        raise LifecycleError(f"unsafe or unavailable lifecycle state directory: {exc}") from exc
    os.close(fd)
    return life, life / "state.json", life / "finalize.lock"


def locked(lock_path: Path):
    class Lock:
        def __enter__(self):
            parent = secure_dir(lock_path.parent, create=False)
            try:
                fd = os.open(lock_path.name, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=parent)
            finally:
                os.close(parent)
            self.fd = fd
            fcntl.flock(fd, fcntl.LOCK_EX)
            return self

        def __exit__(self, *_):
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
    return Lock()


SWITCHED = ("the vault's state layout or sync.owner changed while this command waited for its lock; nothing was "
            "written, run it again")


@contextlib.contextmanager
def writer_lock(vault: Path, lock_path: Path, args: argparse.Namespace | None = None):
    """``locked`` for a writer that chose ``lock_path`` before it could wait.

    A ``sync.owner`` switch holds this lock while it publishes the config and retires the state folder, so the
    layout, and the owner check of a command line (``args`` with ``config``), are repeated once the lock is held.
    """
    with locked(lock_path):
        if layout(vault, False)[2] != lock_path:
            raise LifecycleError(SWITCHED)
        if hasattr(args, "config"):
            try:
                refuse_state_disagreement(Path(args.config) if args.config else None, vault)
            except LifecycleError as exc:
                raise LifecycleError(f"{SWITCHED}: {exc}") from exc
        yield


def load_state(path: Path, vault: Path) -> dict:
    if path.is_symlink():
        raise LifecycleError("lifecycle state is not a regular file")
    if not path.exists():
        return {"version": 1, "vault": str(vault), "pending": {}}
    if not path.is_file():
        raise LifecycleError("lifecycle state is not a regular file")
    parent = secure_dir(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise LifecycleError("lifecycle state is not a regular file")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = -1
                state = json.load(stream)
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, ValueError) as exc:
        raise LifecycleError(f"cannot read lifecycle state safely: {exc}") from exc
    finally:
        os.close(parent)
    if not isinstance(state, dict) or state.get("version") != 1 or state.get("vault") != str(vault) or not isinstance(state.get("pending"), dict):
        raise LifecycleError("lifecycle state has an incompatible or changed vault boundary")
    for entry in state["pending"].values():
        if not isinstance(entry, dict) or not isinstance(entry.get("captures"), dict) or not entry["captures"]:
            raise LifecycleError("obsolete or malformed pending capture; state retained")
        if entry.get("log_date") and entry.get("log_format_version") != 1:
            raise LifecycleError("obsolete pending log retry; state retained")
    if "retrieval" in state:
        obligation = state["retrieval"]
        if (not isinstance(obligation, dict) or not isinstance(obligation.get("owner"), str)
                or not isinstance(obligation.get("token"), str) or not obligation["token"]):
            raise LifecycleError("lifecycle retrieval obligation is malformed")
    return state


def atomic_json(path: Path, value: dict) -> None:
    parent = secure_dir(path.parent)
    name = f".state-{os.getpid()}-{os.urandom(8).hex()}"
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Replacing a swapped symlink replaces the link itself, never its target.
        os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        try:
            os.unlink(name, dir_fd=parent)
        except FileNotFoundError:
            pass
        os.close(parent)


def resolve_page(vault: Path, cwd: Path, raw: str) -> Path | None:
    candidate = canonical(Path(raw) if Path(raw).is_absolute() else cwd / raw)
    # A missing wiki/ must not make ordinary out-of-vault captures fail.
    # Resolve non-strictly so an intended future wiki destination still maps
    # consistently, while unrelated caller-relative paths return immediately.
    wiki = canonical(vault / "wiki")
    try:
        rel = candidate.relative_to(wiki)
    except ValueError:
        return None
    if not candidate.name.lower().endswith(".md") or candidate.name.lower() in {"index.md", "log.md", "_plan.md"}:
        return None
    return candidate


def digest(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LifecycleError(f"cannot read changed page safely {path}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LifecycleError(f"changed page is not a regular file: {path}")
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError as exc:
        raise LifecycleError(f"cannot read changed page {path}: {exc}") from exc


def capture(args: argparse.Namespace) -> None:
    vault = Path(args.vault).resolve(strict=True)
    page = resolve_page(vault, Path(args.cwd).resolve(), args.path)
    if page is None:
        return
    owner = args.owner or "manual"
    tool = args.tool or "manual"
    if args.owner and not args.tool:
        raise LifecycleError("owned capture requires a tool identity")
    life, state_path, lock_path = layout(vault, True)
    with writer_lock(vault, lock_path, args):
        capture_locked(vault, page, owner, tool, state_path)


def capture_locked(vault: Path, page: Path, owner: str, tool: str, state_path: Path) -> None:
    """Capture with the lifecycle lock held by the caller."""
    state = load_state(state_path, vault)
    for other_key, other_entry in state["pending"].items():
        other_captures = other_entry["captures"]
        if any(candidate != owner for candidate in other_captures):
            raise LifecycleError(
                "another writer session owns pending wiki work; refusing a concurrent capture "
                f"without changing it: {other_key}"
            )
    key = str(page)
    entry = state["pending"].get(key)
    if entry is None:
        before = digest(page)
        entry = {"existed": before is not None, "before": before, "changed": False, "captures": {}}
    captures = entry.setdefault("captures", {})
    owner_tools = captures.setdefault(owner, {})
    # Preserve the first pre-write snapshot through edits and repair retries.
    owner_tools.setdefault(tool, "active")
    entry["path"] = str(page)
    state["pending"][key] = entry
    atomic_json(state_path, state)


_VALIDATORS: dict[Path, object] = {}


def validator_module(validator: Path):
    """The validator module, loaded once per process (a subprocess per page made large batches miss hook timeouts)."""
    real = validator.resolve(strict=True)
    if real not in _VALIDATORS:
        from module_loading import load_source
        # The validator imports its siblings (okf_paths) the way a script run from its own directory does.
        sys.path.insert(0, str(real.parent))
        try:
            _VALIDATORS[real] = load_source("lifecycle_validate", str(real))
        finally:
            sys.path.remove(str(real.parent))
    # Without PyYAML the validator calls every page invalid; that is the interpreter's fault, not the page's.
    if getattr(_VALIDATORS[real], "yaml", True) is None:
        raise LifecycleError(f"Python environment problem: {sys.executable} cannot import yaml (PyYAML), so the page was not "
                             "checked. Choose an interpreter that has it with PYTHON or `setup --configure --python`")
    return _VALIDATORS[real]


def validate(path: Path, validator: Path, vault: Path) -> str | None:
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        return f"changed page is not a regular file: {path}"
    # The vault names the bundle whose okf_version selects the rules; a nested folder called wiki is not one.
    try:
        result = validator_module(validator).validate_file(str(path), str(vault / "wiki"))
    except LifecycleError:
        raise
    except Exception as exc:  # a validator crash invalidates that page, not the whole batch
        return f"validator failed: {exc}"
    return None if result["valid"] else json.dumps(result)


def record(args: argparse.Namespace) -> None:
    vault = Path(args.vault).resolve(strict=True)
    page = resolve_page(vault, Path(args.cwd).resolve(), args.path)
    if page is None:
        return
    owner = args.owner or "manual"
    tool = args.tool or "manual"
    if args.owner and not args.tool:
        raise LifecycleError("owned record requires a tool identity")
    life, state_path, lock_path = layout(vault, True)
    validator = Path(args.validator).resolve(strict=True)
    with writer_lock(vault, lock_path, args):
        state = load_state(state_path, vault)
        key = str(page)
        entry = state["pending"].get(key)
        if entry is None:
            if owner != "manual":
                raise LifecycleError("postwrite result has no matching owner capture")
            before = None
            entry = {"existed": False, "before": None, "changed": False, "captures": {"manual": {"manual": "active"}}}
        captures = entry.setdefault("captures", {})
        owner_tools = captures.get(owner)
        if owner_tools is None or tool not in owner_tools:
            if owner != "manual":
                raise LifecycleError("postwrite result does not match a captured owner/tool pair")
            owner_tools = captures.setdefault(owner, {tool: "active"})
        owner_tools[tool] = "settled"
        now = digest(page)
        if now == entry.get("before") and not entry.get("publication_started"):
            active = any(status == "active" for tools in captures.values() for status in tools.values())
            if not active:
                state["pending"].pop(key, None)
            else:
                state["pending"][key] = entry
            atomic_json(state_path, state)
            print("clean")
            return
        entry["changed"] = True
        entry["after"] = now
        entry["path"] = str(page)
        state["pending"][key] = entry
        atomic_json(state_path, state)
        issue = validate(page, validator, vault)
        if issue:
            print(f"invalid changed page; batch retained for repair: {page}\n{issue}", file=sys.stderr)
            raise LifecycleError("changed page failed validation")
    print("pending")


def read_log_at(parent_fd: int) -> tuple[str, tuple[int, int, int, int, str] | None]:
    try:
        fd = os.open("log.md", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent_fd)
    except FileNotFoundError:
        return "", None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LifecycleError("refusing non-regular wiki/log.md")
        hasher = hashlib.sha256()
        chunks = []
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            while chunk := stream.read(1024 * 1024):
                hasher.update(chunk)
                chunks.append(chunk)
        return b"".join(chunks).decode("utf-8"), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, hasher.hexdigest())
    finally:
        if fd >= 0:
            os.close(fd)


def same_public_parent(parent_path: Path, pinned_fd: int) -> bool:
    try:
        current = secure_dir(parent_path)
    except OSError:
        return False
    try:
        pinned = os.fstat(pinned_fd)
        candidate = os.fstat(current)
        return (pinned.st_dev, pinned.st_ino) == (candidate.st_dev, candidate.st_ino)
    finally:
        os.close(current)


def create_log_temp(parent_fd: int) -> tuple[int, str]:
    """Create a temporary log inode solely in the already-pinned wiki dir."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(32):
        name = f".log-{os.getpid()}-{os.urandom(12).hex()}"
        try:
            return os.open(name, flags, 0o600, dir_fd=parent_fd), name
        except FileExistsError:
            continue
    raise LifecycleError("could not allocate a unique temporary log file")


def cleanup_temp_at(parent_fd: int, name: str | None, identity: tuple[int, int] | None) -> None:
    if not name or not identity:
        return
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) == identity:
            os.unlink(name, dir_fd=parent_fd)
    except OSError:
        # A missing, replaced, or otherwise inaccessible name is not safe to unlink.
        pass


def safe_log_update(log: Path, entries: list[tuple[str, str]], today: str) -> None:
    title = "# Directory Update Log"
    prose = {"Creation": "Added", "Update": "Revised", "Deletion": "Removed"}
    bullets = []
    from urllib.parse import quote
    for verb, rel in entries:
        # wiki/log.md lives at the wiki root, so page paths are relative to it.
        href = "./" + quote(rel, safe="/")
        label = "".join(("\\n" if ch == "\n" else "\\r" if ch == "\r" else "\\" + ch if ch in string.punctuation else ch) for ch in rel)
        if verb == "Deletion":
            # Deletions describe the event without adding a link to a missing target.
            bullets.append(f"* **Deletion**: Removed {label}.")
        else:
            bullets.append(f"* **{verb}**: {prose[verb]} [{label}]({href}).")
    parent_path = log.parent
    try:
        parent_fd = secure_dir(parent_path)
    except OSError as exc:
        raise LifecycleError(f"unsafe wiki/log.md parent: {exc}") from exc
    temp_name = None
    temp_identity = None
    temp_fd = None
    try:
        old, preimage = read_log_at(parent_fd)
        lines = old.lstrip("\ufeff").splitlines()
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and lines[0].strip() == title:
            lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        heading = f"## {today}"
        section_start = next((i for i, line in enumerate(lines) if line.strip() == heading), None)
        if section_start is None:
            lines = [heading, *bullets, "", *lines]
        else:
            section_end = next((i for i in range(section_start + 1, len(lines))
                                if lines[i].startswith("## ")), len(lines))
            existing = set(lines[section_start + 1:section_end])
            add = [bullet for bullet in bullets if bullet not in existing]
            if add:
                insert_at = section_start + 1
                while insert_at < section_end and not lines[insert_at].strip():
                    insert_at += 1
                lines[insert_at:insert_at] = add
        content = title + "\n\n" + "\n".join(lines).rstrip("\n") + "\n"

        fd, temp_name = create_log_temp(parent_fd)
        temp_fd = fd
        temp_stat = os.fstat(fd)
        temp_identity = (temp_stat.st_dev, temp_stat.st_ino)
        if not same_public_parent(parent_path, parent_fd):
            raise LifecycleError("wiki directory mapping changed while preparing wiki/log.md")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            temp_fd = None
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())

        # Recheck both the public parent mapping and the original log preimage at
        # the last possible point before replacing within the pinned directory.
        if not same_public_parent(parent_path, parent_fd):
            raise LifecycleError("wiki directory mapping changed before publishing wiki/log.md")
        current, current_identity = read_log_at(parent_fd)
        if current_identity != preimage or current != old:
            raise LifecycleError("wiki/log.md changed concurrently; preserving the newer log")
        temp_info = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
        if (temp_info.st_dev, temp_info.st_ino) != temp_identity:
            raise LifecycleError("temporary log file changed before publication")
        os.replace(temp_name, log.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        if not same_public_parent(parent_path, parent_fd):
            raise LifecycleError("wiki directory mapping changed during log publication")
    except (OSError, UnicodeError) as exc:
        raise LifecycleError(f"cannot safely publish wiki/log.md: {exc}") from exc
    finally:
        if temp_fd is not None:
            os.close(temp_fd)
        if temp_name:
            cleanup_temp_at(parent_fd, temp_name, temp_identity)
        os.close(parent_fd)


def pending_status(vault: Path) -> str:
    """Observe content/retrieval obligations without creating state or a lock.

    This is only a shutdown deferral check, never authorization to recover an
    owner. Atomic state replacement makes a read sufficient while tasks run.
    """
    vault = vault.resolve(strict=True)
    _, state_path, _ = layout(vault, False)
    state = load_state(state_path, vault)
    return "pending" if state["pending"] or state.get("retrieval") else "clean"


def retrieval_status(vault: Path) -> dict:
    """Read-only retry diagnostics; never creates a lock or state directory."""
    try:
        _, state_path, _ = layout(vault, False)
        if not state_path.exists() and not state_path.is_symlink():
            return {"pending": False}
        state = load_state(state_path, vault)
        obligation = state.get("retrieval")
        return {"pending": bool(obligation), **(obligation or {})}
    except (OSError, ValueError, LifecycleError) as exc:
        return {"pending": None, "error": str(exc)}


def acknowledge_retrieval(vault: Path, token: str) -> bool:
    """Acknowledge only this published generation, with current source proof."""
    from module_loading import load_source
    indexer = load_source("lifecycle_bm25", str(Path(__file__).with_name("bm25-index.py")))
    _, state_path, lock_path = layout(vault, False)
    if not state_path.exists():
        return False
    with locked(lock_path):
        if layout(vault, False)[2] != lock_path:
            return False  # a sync.owner switch: caches are not carried over, and the new index is built afresh
        state = load_state(state_path, vault)
        if state["pending"] or state.get("retrieval", {}).get("token") != token:
            return False
        try:
            index_path = indexer.safe_output(vault, indexer.DEFAULT_INDEX)
            data = indexer.load_index(index_path)
            if (not indexer.history_available(index_path, data)
                    or data.get("sourceHashes") != indexer.source_manifest(vault)):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        state.pop("retrieval", None)
        atomic_json(state_path, state)
        return True


def refresh_retrieval(vault: Path, script: str, token: str) -> bool:
    error = None
    try:
        if scope_not_ignored(vault, "retrieval"):
            error = "retrieval outputs are not effectively Git-ignored"
        else:
            retrieval = Path(script).resolve(strict=True)
            result = subprocess.run([sys.executable, str(retrieval), "build", "--vault", str(vault)],
                                    text=True, capture_output=True, timeout=10)
            if result.returncode:
                error = "build failed"
            else:
                acknowledge_retrieval(vault, token)
    except (OSError, ValueError, subprocess.TimeoutExpired, LifecycleError) as exc:
        error = str(exc)
    _, state_path, lock_path = layout(vault, False)
    with locked(lock_path):
        if layout(vault, False)[2] != lock_path:
            return False
        state = load_state(state_path, vault)
        obligation = state.get("retrieval")
        if obligation:
            if obligation.get("token") == token:
                obligation["lastError"] = error or "build not acknowledged: source/cache changed or active capture"
                atomic_json(state_path, state)
            return False
    return True


def index_baseline(vault: Path, indexer) -> dict[str, str] | None:
    """Source hashes recorded by the current-scheme BM25 index, or None without a usable baseline."""
    try:
        path = indexer.safe_output(vault, indexer.DEFAULT_INDEX)
        data = indexer.load_index(path)
        if not indexer.history_available(path, data):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    hashes = data.get("sourceHashes")
    current = (data.get("projectionScheme") == indexer.projection.SCHEME
               and data.get("policyScheme") == indexer.retrieval_policy.SCHEME)
    return hashes if current and isinstance(hashes, dict) else None


def load_indexer():
    from module_loading import load_source
    return load_source("lifecycle_bm25", str(Path(__file__).with_name("bm25-index.py")))


def scope_not_ignored(vault: Path, label: str) -> bool:
    """True when the existing exclusion diagnostic says the derived-state scope (retrieval or lifecycle) is visible to Git (or tracked)."""
    return any(message.partition("setup diagnostic: ")[2].startswith(label + " ") for message in exclusion_diagnostic(vault, (label,)))


def heal_retrieval(vault: Path, script: str, timeout: float) -> str:
    """Session-start self-heal: rebuild a missing or stale BM25 index within a deadline.

    Writes only the derived cache under .vault-meta/retrieval/ (a build also
    clears a pending retrieval retry in the lifecycle state). Never touches
    pages, navigation or the log; unfinalized lifecycle work is left alone, and
    nothing is written while Git would see the cache (that scope is reported by
    `diagnose`; the runtime never edits ignore rules).
    """
    try:
        if scope_not_ignored(vault, "retrieval"):
            return "not-ignored"
        indexer = load_indexer()
        retry = retrieval_status(vault)
        if retry.get("error"):
            return "failed"
        if not retry.get("pending") and index_baseline(vault, indexer) == indexer.source_manifest(vault):
            return "current"
        _, state_path, _ = layout(vault, False)
        if state_path.exists() and load_state(state_path, vault)["pending"]:
            return "pending"
        result = subprocess.run([sys.executable, str(Path(script).resolve(strict=True)), "build", "--vault", str(vault)],
                                text=True, capture_output=True, timeout=timeout)
        return "rebuilt" if result.returncode == 0 else "failed"
    except (OSError, ValueError, subprocess.SubprocessError, LifecycleError):
        return "failed"


# Run-scoped detection of wiki changes made outside the write/edit tools (shell commands).
#
# Before the first shell command of an agent run a page-hash snapshot of the eligible wiki
# sources is stored in .vault-meta/lifecycle/oob-<owner>.json (under the lifecycle lock,
# written atomically). At run end `detect` merges the pages that differ from it, and are not
# already captured, into the same locked finalize batch as the captured pages, and deletes
# the snapshot. Without a snapshot nothing is detected, so edits made between sessions
# (Obsidian, Git sync) are never logged here; the start-time BM25 self-heal and the next
# finalize publish them. A snapshot is discarded when its session starts again (crash before
# the run end) and never used or kept past SNAPSHOT_MAX_AGE.
SNAPSHOT_MAX_AGE = 24 * 3600
OUT_OF_BAND_TOOL = "out-of-band"
MAX_LISTED = 10


def snapshot_name(owner: str) -> str:
    if not owner:
        raise LifecycleError("a snapshot needs an owner")
    return "oob-" + re.sub(r"[^A-Za-z0-9._-]", "_", owner) + ".json"


def read_snapshot(parent: int, name: str, vault: Path, owner: str | None = None) -> dict | None:
    """The named snapshot when it is well-formed, current for this vault and unexpired; otherwise None."""
    try:
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    if not (isinstance(data, dict) and data.get("version") == 1 and data.get("vault") == str(vault)
            and isinstance(data.get("owner"), str) and isinstance(data.get("pages"), dict)
            and isinstance(data.get("created"), (int, float))):
        return None
    if (owner is not None and data["owner"] != owner) or time.time() - data["created"] > SNAPSHOT_MAX_AGE:
        return None
    return data


def snapshot_names(parent: int) -> list[str]:
    return [name for name in os.listdir(parent) if name.startswith("oob-") and name.endswith(".json")]


def discard_snapshot(vault: Path, owner: str) -> None:
    life, _, lock_path = layout(vault, False)
    if not (life / snapshot_name(owner)).exists():
        return
    with locked(lock_path):
        parent = secure_dir(life)
        try:
            os.unlink(snapshot_name(owner), dir_fd=parent)
        except FileNotFoundError:
            pass
        finally:
            os.close(parent)


def take_snapshot(vault: Path, owner: str, args: argparse.Namespace | None = None) -> str:
    """Store the pre-run page hashes unless this run already has them. Returns 'taken', 'exists', 'no-wiki' or 'not-ignored'.

    Nothing is written, not even the lock file, while the existing exclusion diagnostic reports
    .vault-meta/lifecycle/ as visible to Git (or tracked): the snapshot holds the session id, the
    absolute vault path and every page hash, and Obsidian Git could commit it. The runtime never
    edits ignore rules; `diagnose` reports the missing one.
    """
    if not (vault / "wiki").is_dir():
        return "no-wiki"
    if scope_not_ignored(vault, "lifecycle"):
        return "not-ignored"
    indexer = load_indexer()
    life, _, lock_path = layout(vault, True)
    with writer_lock(vault, lock_path, args):
        parent = secure_dir(life)
        try:
            if read_snapshot(parent, snapshot_name(owner), vault, owner) is not None:
                return "exists"
            atomic_json(life / snapshot_name(owner), {
                "version": 1, "vault": str(vault), "owner": owner, "created": time.time(),
                "pages": indexer.source_manifest(vault),
            })
            # Snapshots of runs that never ended (crash) are dropped once they are too old to be used.
            for name in snapshot_names(parent):
                if name != snapshot_name(owner) and time.time() - os.stat(name, dir_fd=parent).st_mtime > SNAPSHOT_MAX_AGE:
                    os.unlink(name, dir_fd=parent)
        finally:
            os.close(parent)
    return "taken"


def account_published(life: Path, vault: Path, keys) -> None:
    """Pages finalized through the capture path are logged there; no snapshot may report them again.

    Called with the lifecycle lock held, before the pending record is removed, so a
    crash can only repeat this idempotent update.
    """
    if not life.is_dir():
        return
    now = {Path(key).relative_to(vault).as_posix(): digest(Path(key)) for key in keys}
    parent = secure_dir(life)
    try:
        for name in snapshot_names(parent):
            data = read_snapshot(parent, name, vault)
            if data is None:
                continue
            pages = data["pages"]
            before = dict(pages)
            for rel, value in now.items():
                if value is None:
                    pages.pop(rel, None)
                else:
                    pages[rel] = value
            if pages != before:
                atomic_json(life / name, data)
    finally:
        os.close(parent)


def merge_out_of_band(vault: Path, middleware: Path, owner: str, in_group, report: dict,
                      args: argparse.Namespace | None = None) -> dict[str, str]:
    """Add this run's out-of-band page changes to the pending batch, inside the lifecycle lock.

    Pages that differ from the run's snapshot and are not already pending (captured) become
    Creation/Update/Deletion entries owned by `owner`, so one finalize publishes captured and
    out-of-band pages together before the BM25 rebuild. Findings go into `report`: a secret in
    a changed page is reported (the bytes already exist, so it cannot be refused) and an
    invalid page is reported and left out so it cannot hold the batch back. The snapshot is
    deleted once consumed; it is kept while another writer's pending work blocks the merge.

    Returns the merged pages that passed validation (state key -> content digest), so the
    finalize that follows does not validate them again.
    """
    life, state_path, lock_path = layout(vault, False)
    name = snapshot_name(owner)
    if not (life / name).exists():
        return {}
    from module_loading import load_source
    indexer = load_indexer()
    secrets = load_source("lifecycle_secret_scan", str(middleware / "secret_scan.py"))
    with writer_lock(vault, lock_path, args):
        parent = secure_dir(life)
        try:
            snapshot = read_snapshot(parent, name, vault, owner)
            if snapshot is None:
                # Unreadable, foreign or expired: never trust it to attribute changes.
                try:
                    os.unlink(name, dir_fd=parent)
                except FileNotFoundError:
                    pass
                return {}
            state = load_state(state_path, vault)
            if any(not in_group(capture_owner) for entry in state["pending"].values()
                   for capture_owner in entry["captures"]):
                report["busy"] = True
                return {}
            before = snapshot["pages"]
            current = indexer.source_manifest(vault)
            changed = sorted(rel for rel in before.keys() | current.keys()
                             if before.get(rel) != current.get(rel) and str(vault / rel) not in state["pending"])
            found: dict[str, list[str]] = {}
            invalid: dict[str, str] = {}
            valid: dict[str, str] = {}
            for rel in changed:
                if rel not in current:
                    continue
                page = vault / rel
                text = page.read_text(encoding="utf-8", errors="replace")
                if not secrets.has_opt_out(text):
                    lines = [f"line {finding.line} ({finding.kind})" for finding in secrets.scan_text(text)]
                    if lines:
                        found[rel] = list(dict.fromkeys(lines))[:MAX_LISTED]
                issue = validate(page, middleware / "validate.py", vault)
                if issue:
                    invalid[rel] = " ".join(issue.split())[:300]
                else:
                    valid[str(page)] = current[rel]
            merged = [rel for rel in changed if rel not in invalid]
            for rel in merged:
                key = str(vault / rel)
                state["pending"][key] = {
                    "existed": rel in before, "before": before.get(rel), "changed": True, "after": current.get(rel),
                    "path": key, "captures": {owner: {OUT_OF_BAND_TOOL: "settled"}},
                }
            if merged:
                atomic_json(state_path, state)
            os.unlink(name, dir_fd=parent)
            report.update({
                "created": [rel for rel in merged if rel not in before],
                "updated": [rel for rel in merged if rel in before and rel in current],
                "removed": [rel for rel in merged if rel not in current],
                "secrets": found, "invalid": invalid,
            })
            return valid
        except (OSError, ValueError) as exc:
            raise LifecycleError(f"cannot detect out-of-band wiki changes: {exc}") from exc
        finally:
            os.close(parent)


def out_of_band_report(token: str, found: dict) -> dict:
    """The finalize result plus the user-visible summary and, for secrets only, the model-visible notice."""
    result = {"status": token, "summary": None, "modelNotice": None}
    merged = [found.get(key, []) for key in ("updated", "created", "removed")]
    invalid = found.get("invalid", {})
    secrets = found.get("secrets", {})
    conflicts = found.get("conflictCopies", [])
    if not any(merged) and not invalid and not conflicts:
        return result
    notes = []
    if any(merged):
        counts = f"{len(merged[0])} updated, {len(merged[1])} created, {len(merged[2])} removed"
        listed = (found["created"] + found["updated"] + found["removed"])[:MAX_LISTED]
        more = ", ..." if sum(map(len, merged)) > MAX_LISTED else ""
        notes.append(f"Obsidian wiki: pages changed by shell commands outside the write/edit tools ({counts}: {', '.join(listed)}{more}); "
                     "navigation and log were updated and the BM25 index "
                     + ("refresh is pending a retry." if token == "synced-retrieval-pending" else "was refreshed."))
    if invalid:
        notes.append("Obsidian wiki: not finalized because they fail validation (not retried; repair them with the edit tool): "
                     + "; ".join(f"{rel}: {issue}" for rel, issue in invalid.items()) + ".")
    if conflicts:
        more = ", ..." if len(conflicts) > MAX_LISTED else ""
        notes.append(f"Obsidian wiki: {len(conflicts)} page(s) written in this run look like cloud-drive conflict copies of an existing page "
                     f"({', '.join(conflicts[:MAX_LISTED])}{more}); reconcile each copy with its base page and delete the copy.")
    if secrets:
        listing = "; ".join(f"{rel}: {', '.join(lines)}" for rel, lines in secrets.items())
        notes.append(f"Likely secret(s) found in {', '.join(secrets)}.")
        result["modelNotice"] = (f"The secret scan found likely secrets (values not shown) in wiki pages written outside write/edit, so they could not be refused: {listing}. "
                                 "Tell the user, remove the values with the edit tool, and use write/edit for wiki changes so the secret check applies.")
    return {**result, "summary": " ".join(notes)}


def detect(args: argparse.Namespace) -> dict:
    """Run-end finalize: captured pages plus this run's out-of-band changes in one batch."""
    found: dict = {}
    status = io.StringIO()
    with contextlib.redirect_stdout(status):
        finalize(argparse.Namespace(vault=args.vault, middleware=args.middleware, retrieval_script=args.retrieval_script,
                                    owner=None, recover_owner=args.owner, recover_children=args.recover_children,
                                    detect_owner=args.owner, oob_report=found,
                                    config=getattr(args, "config", None)))
    return out_of_band_report(status.getvalue().strip(), found)


def finalize(args: argparse.Namespace) -> None:
    vault = Path(args.vault).resolve(strict=True)
    life, state_path, lock_path = layout(vault, False)
    detect_owner = getattr(args, "detect_owner", None)
    if not detect_owner and not state_path.exists():
        print("clean")
        return
    middleware = Path(args.middleware).resolve(strict=True)
    validator = middleware / "validate.py"
    sync = middleware / "sync.py"
    owner = args.recover_owner or args.owner or "manual"
    recover_active = args.recover_owner is not None or (args.owner is None and args.recover_owner is None)
    recover_children = getattr(args, "recover_children", False)
    if recover_children and args.recover_owner is None:
        raise LifecycleError("--recover-children requires --recover-owner")

    def in_group(candidate: str) -> bool:
        # A recovering session also owns its subagents' captures (OWNER:<agent>).
        return candidate == owner or (recover_children and candidate.startswith(owner + ":"))

    # Run end: out-of-band pages join the pending batch before anything is published, so one
    # locked finalize covers them and the captured pages, ahead of the BM25 rebuild below.
    validated: dict[str, str] = {}
    if detect_owner:
        validated = merge_out_of_band(vault, middleware, detect_owner, in_group, args.oob_report, args)
        life, state_path, lock_path = layout(vault, False)
        if not state_path.exists():
            print("clean")
            return
    with writer_lock(vault, lock_path, args):
        state = load_state(state_path, vault)
        all_pending = state["pending"]
        if not all_pending:
            obligation = state.get("retrieval")
            # An unrelated read-only session must not turn shutdown into repair.
            retry_token = (obligation.get("token") if obligation and args.retrieval_script
                           and (owner == "manual" or in_group(obligation.get("owner", ""))) else None)
            if not retry_token:
                print("clean")
                return
        else:
            retry_token = None
    if retry_token:
        print("synced" if refresh_retrieval(vault, args.retrieval_script, retry_token) else "synced-retrieval-pending")
        return
    with writer_lock(vault, lock_path, args):
        state = load_state(state_path, vault)
        all_pending = state["pending"]

        def captures_for(entry: dict) -> dict[str, dict[str, str]]:
            return entry["captures"]

        foreign = sorted({capture_owner for entry in all_pending.values()
                          for capture_owner in captures_for(entry) if not in_group(capture_owner)})
        owned = {key: entry for key, entry in all_pending.items()
                 if any(in_group(capture_owner) for capture_owner in captures_for(entry))}
        # A session-end recovery that owns nothing leaves foreign work untouched
        # without blocking. Readers (--owner) and the manual CLI still refuse.
        if foreign and (owned or args.recover_owner is None):
            raise LifecycleError(
                "pending wiki work belongs to another writer session; it was not changed; "
                f"owner(s): {', '.join(foreign)}"
            )
        if not owned:
            print("clean")
            return

        recovered = False
        for entry in owned.values():
            captures = captures_for(entry)
            for capture_owner, owner_tools in captures.items():
                if not in_group(capture_owner):
                    continue
                active = [tool for tool, status in owner_tools.items() if status == "active"]
                if active and not recover_active:
                    raise LifecycleError(
                        "writer has an active prewrite capture; dependent navigation is blocked until its tool result or explicit owner recovery"
                    )
                for tool in active:
                    owner_tools[tool] = "settled"
                    recovered = True
            entry["captures"] = captures
        if recovered:
            atomic_json(state_path, state)

        reconciled = False
        for key, entry in list(owned.items()):
            path = Path(key)
            current = digest(path)
            if current == entry.get("before") and not entry.get("publication_started"):
                state["pending"].pop(key, None)
                reconciled = True
                continue
            if current != entry.get("after") or not entry.get("changed"):
                entry["changed"] = True
                entry["after"] = current
                entry["path"] = str(path)
                state["pending"][key] = entry
                reconciled = True
        if reconciled:
            atomic_json(state_path, state)
        pending = {k: v for k, v in owned.items() if k in state["pending"] and v.get("changed")}
        if not pending:
            print("synced-retrieval-pending" if args.retrieval_script and state.get("retrieval") else "clean")
            return
        problems = []
        for raw, entry in pending.items():
            path = Path(raw)
            if validated.get(raw) == digest(path):
                continue  # the merge validated these exact bytes moments ago
            issue = validate(path, validator, vault)
            if issue:
                problems.append(f"{path}: {issue}")
        if problems:
            raise LifecycleError("pending wiki batch is invalid; changes retained:\n" + "\n".join(problems))
        for entry in pending.values():
            entry["publication_started"] = True
        atomic_json(state_path, state)
        result = subprocess.run([sys.executable, str(sync), str(vault), "--json"], text=True, capture_output=True)
        if result.returncode:
            raise LifecycleError("wiki index synchronization failed; pending batch retained:\n" + (result.stdout + result.stderr))
        today = datetime.now(timezone.utc).date().isoformat()
        log_entries: dict[str, list[tuple[str, str]]] = {}
        log_metadata_persisted = False
        for raw, entry in sorted(pending.items()):
            page = Path(raw)
            try:
                rel = page.relative_to(vault / "wiki").as_posix()
            except ValueError as exc:
                raise LifecycleError("pending path escaped captured vault boundary") from exc
            current = digest(page)
            if current is None:
                log_item = ("Deletion", rel) if entry.get("existed") else None
            elif current != entry.get("before"):
                log_item = ("Update" if entry.get("existed") else "Creation", rel)
            else:
                log_item = None
            if log_item:
                if not entry.get("log_date"):
                    entry["log_date"] = today
                    log_metadata_persisted = True
                if entry.get("log_format_version") != 1:
                    entry["log_format_version"] = 1
                    log_metadata_persisted = True
                log_entries.setdefault(entry["log_date"], []).append(log_item)
        if log_metadata_persisted:
            atomic_json(state_path, state)
        for log_date, entries in sorted(log_entries.items()):
            safe_log_update(vault / "wiki" / "log.md", entries, log_date)
        # The log is lifecycle-owned and excluded from agent writes; sync a second
        # time so generated indexes account for the finalized log contents.
        result = subprocess.run([sys.executable, str(sync), str(vault), "--json"], text=True, capture_output=True)
        if result.returncode:
            raise LifecycleError("index sync after log update failed; batch retained:\n" + (result.stdout + result.stderr))
        for raw, entry in pending.items():
            if digest(Path(raw)) != entry.get("after"):
                raise LifecycleError("changed page changed during finalization; batch retained for validation")
        # Advisory only (never refuses): an external layout means a cloud-drive folder, where a second copy of a
        # changed page appears as "page (1).md". Only this run's captured and detected pages are looked at.
        report = getattr(args, "oob_report", None)
        if report is not None and state_external(vault):
            report["conflictCopies"] = conflict_copy_pages(
                vault, [Path(raw).relative_to(vault).as_posix() for raw, entry in pending.items() if entry.get("after")])
        # One atomic transition retains the refresh obligation before removing
        # the last changed-page record. A crash now retries only retrieval.
        token = os.urandom(16).hex()
        if args.retrieval_script or state.get("retrieval"):
            state["retrieval"] = {"token": token, "owner": owner}
        account_published(life, vault, pending)
        for key in pending:
            state["pending"].pop(key, None)
        atomic_json(state_path, state)
    if args.retrieval_script and not refresh_retrieval(vault, args.retrieval_script, token):
        print("synced-retrieval-pending")
    else:
        print("synced")


def _git_ignore_record(vault: Path, path: str) -> tuple[bytes, bytes, bytes] | None:
    result = subprocess.run(
        ["git", "-C", str(vault), "check-ignore", "--no-index", "--verbose",
         "--non-matching", "-z", "--stdin"],
        input=os.fsencode(path) + b"\0", capture_output=True, check=False,
    )
    fields = result.stdout.split(b"\0")
    if len(fields) < 4 or not fields[2]:
        return None
    return tuple(fields[:3])


def _git_directory_ignored(vault: Path, path: str) -> bool:
    directory = _git_ignore_record(vault, path.rstrip("/") + "/")
    if not directory or directory[2].startswith(b"!"):
        return False
    # A directory-only winner excludes descendants. Otherwise require the same
    # rule for the bare path, so a child wildcard cannot match an empty suffix.
    if directory[2].endswith(b"/"):
        return directory == _git_ignore_record(vault, path.rstrip("/") + "/.directory-scope-probe")
    return directory == _git_ignore_record(vault, path.rstrip("/"))


GIT_SCOPES = {
    "retrieval": (
        ".vault-meta/retrieval/bm25.json", ".vault-meta/retrieval/bm25.json.tmp",
        ".vault-meta/retrieval/bm25.json.123-0123456789abcdef.tmp", *HISTORY_GIT_PROBES,
        ".vault-meta/retrieval/chunks.json", ".vault-meta/retrieval/chunks.next.json",
        ".vault-meta/retrieval/chunks.json.123-0123456789abcdef.tmp",
        ".vault-meta/retrieval/chunks.next.json.123-0123456789abcdef.tmp",
        ".vault-meta/retrieval/semantic-refresh.lock", ".vault-meta/retrieval/semantic-refresh.log",
        ".vault-meta/retrieval/index.json",
    ),
    "lifecycle": (
        ".vault-meta/lifecycle/state.json", ".vault-meta/lifecycle/finalize.lock",
        ".vault-meta/lifecycle/.state-diagnostic", ".vault-meta/lifecycle/.state-123-abcd",
        ".vault-meta/lifecycle/oob-claude_00000000-0000-0000-0000-000000000000.json",
    ),
}


def git_worktree(vault: Path) -> Path | None:
    """Distinguish a non-Git folder from an unreadable or broken worktree."""
    selected = vault.resolve(strict=True)
    for parent in (selected, *selected.parents):
        try:
            marker = (parent / ".git").lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(marker.st_mode):
            raise OSError("refusing symlinked .git path")
        top = subprocess.run(["git", "-C", str(selected), "rev-parse", "--show-toplevel"],
                             capture_output=True, check=False)
        if top.returncode or Path(os.fsdecode(top.stdout.removesuffix(b"\n"))).resolve(strict=True) != parent:
            raise OSError("Git worktree root could not be verified; check the .git directory or worktree pointer")
        return parent
    return None


def visible_outputs(vault: Path, label: str) -> list[str]:
    """Check all concrete names in one Git invocation, including exact negations."""
    directory = f".vault-meta/{label}/"
    visible = [] if _git_directory_ignored(vault, directory) else [directory]
    outputs = GIT_SCOPES[label]
    result = subprocess.run(["git", "-C", str(vault), "check-ignore", "--no-index", "-z", "--stdin"],
                            input=b"".join(os.fsencode(path) + b"\0" for path in outputs), capture_output=True)
    if result.returncode not in (0, 1):
        raise OSError(f"git check-ignore failed for {directory} (exit {result.returncode})")
    ignored = set(result.stdout.split(b"\0"))
    visible.extend(path for path in outputs if os.fsencode(path) not in ignored)
    return visible


def tracked_outputs(vault: Path, label: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(vault), "ls-files", "-z", "--", f".vault-meta/{label}/"],
                            capture_output=True)
    if result.returncode:
        raise OSError(f"git ls-files failed for {label} (exit {result.returncode})")
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def exclusion_diagnostic(vault: Path, labels: tuple[str, ...] | None = None) -> list[str]:
    scopes = tuple(GIT_SCOPES) if labels is None else labels
    try:
        selected = vault.resolve(strict=True)
        if state_external(selected) or git_worktree(selected) is None:
            return []
        warnings = []
        for label in scopes:
            visible = visible_outputs(selected, label)
            if visible:
                warnings.append(
                    f"wiki lifecycle: setup diagnostic: {label} derived-state scope is not effectively Git-ignored "
                    f"({', '.join(visible)}); add a reviewed directory-scope ignore rule (runtime will not edit ignores)"
                )
            if tracked_outputs(selected, label):
                warnings.append(f"wiki lifecycle: setup diagnostic: {label} contains tracked Git state; review/untrack it explicitly (runtime will not mutate Git)")
        return warnings
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"wiki lifecycle: setup diagnostic: {label} Git exclusions could not be verified: {exc}"
                for label in scopes]


def refuse_state_disagreement(config: Path | None, vault: Path) -> None:
    """Refuse a write when the config's sync.owner disagrees with the vault's state layout (before any state is touched).

    Without ``--config`` the hook's selection applies (``OBSIDIAN_AGENT_CONFIG``, else the standard user config), so
    the shell-write commands of the middleware guide cannot create ``.vault-meta`` in a vault configured ``external`` or
    ``none``; with no config file at all nothing is compared.
    """
    from config_contract import selected_state_agreement
    message = selected_state_agreement(vault, config)
    if message:
        raise LifecycleError(message)


WRITE_COMMANDS = ("capture", "record", "finalize", "detect", "snapshot", "heal")


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("capture", "record"):
        p = sub.add_parser(name)
        p.add_argument("--vault", required=True)
        p.add_argument("--cwd", required=True)
        p.add_argument("--path", required=True)
        p.add_argument("--owner")
        p.add_argument("--tool")
        if name == "record":
            p.add_argument("--validator", required=True)
    p = sub.add_parser("finalize")
    p.add_argument("--vault", required=True)
    p.add_argument("--middleware", required=True)
    p.add_argument("--retrieval-script")
    p.add_argument("--owner", help="settle only completed work owned by this session")
    p.add_argument("--recover-owner", help="explicitly recover this ended writer session's missing tool results")
    p.add_argument("--recover-children", action="store_true",
                   help="with --recover-owner, also recover captures owned by OWNER:<child> subagents")
    p = sub.add_parser("detect", help="run-end finalize that also publishes this run's out-of-band page changes; prints one JSON result")
    p.add_argument("--vault", required=True)
    p.add_argument("--middleware", required=True)
    p.add_argument("--retrieval-script")
    p.add_argument("--owner", required=True, help="the run's owner; its snapshot is consumed and its captures recovered")
    p.add_argument("--recover-children", action="store_true")
    p = sub.add_parser("snapshot", help="store the run's pre-shell page hashes unless it already has them")
    p.add_argument("--vault", required=True)
    p.add_argument("--owner", required=True)
    p = sub.add_parser("snapshot-discard", help="drop a run snapshot left by a session that never ended its run")
    p.add_argument("--vault", required=True)
    p.add_argument("--owner", required=True)
    p = sub.add_parser("heal", help="rebuild a missing or stale BM25 index within a deadline")
    p.add_argument("--vault", required=True)
    p.add_argument("--retrieval-script", required=True)
    p.add_argument("--timeout", type=float, default=4.0)
    for name in ("diagnose", "pending"):
        p = sub.add_parser(name)
        p.add_argument("--vault", required=True)
    for name, p in sub.choices.items():
        if name not in ("diagnose", "pending"):
            p.add_argument("--config", help="selected integration config; refuse the write when its sync.owner and the vault's state layout disagree")
    args = parser.parse_args()
    try:
        # snapshot-discard only deletes a stale run snapshot, so it compares only against an explicit --config.
        if args.command in WRITE_COMMANDS or getattr(args, "config", None) is not None:
            refuse_state_disagreement(Path(args.config) if getattr(args, "config", None) is not None else None, Path(args.vault))
        if args.command == "capture": capture(args)
        elif args.command == "record": record(args)
        elif args.command == "finalize": finalize(args)
        elif args.command == "pending": print(pending_status(Path(args.vault)))
        elif args.command == "detect": print(json.dumps(detect(args), ensure_ascii=False, sort_keys=True))
        elif args.command == "snapshot": print(take_snapshot(Path(args.vault).resolve(strict=True), args.owner, args))
        elif args.command == "snapshot-discard": discard_snapshot(Path(args.vault).resolve(strict=True), args.owner)
        elif args.command == "heal": print(heal_retrieval(Path(args.vault).resolve(strict=True), args.retrieval_script, args.timeout))
        else:
            for message in exclusion_diagnostic(Path(args.vault)):
                print(message, file=sys.stderr)
        return 0
    except (LifecycleError, OSError, subprocess.SubprocessError) as exc:
        print(f"wiki lifecycle: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
