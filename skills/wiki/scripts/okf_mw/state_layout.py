#!/usr/bin/env python3
"""Where the package keeps its own state for one vault (stdlib only).

``sync.owner`` (read and validated only by ``scripts/config_contract.py``) says who syncs the vault:

* ``obsidian-git`` (the default): state stays in ``<vault>/.vault-meta/{retrieval,lifecycle}/`` and the
  ownership journal where ``ownership.py`` has always put it. Nothing in this module changes that.
* ``external`` / ``none``: the vault is synced by something that would copy ``.vault-meta`` (a cloud drive)
  or not synced at all, so every file the package writes lives OUTSIDE the vault, in
  ``${XDG_STATE_HOME:-$HOME/.local/state}/obsidian-second-brain/vaults/<id>/`` where ``<id>`` is the first 16
  hex digits of the SHA-256 of the vault's canonical real path (UTF-8 bytes of ``os.path.realpath``).

The layout is selected by a marker, not by configuration: ``resolve(vault)`` returns ``external`` exactly when
``<state dir>/vault.json`` exists for that vault id. Modules that only know the vault path (middleware, index
and cache builders) therefore resolve without reading the config; every entry point that does read the config
calls ``agreement_message`` (through ``config_contract.state_agreement``) before writing, so a config that names an external owner can never fall back to
writing ``.vault-meta`` into the synced vault.

The same rule (realpath, sha256[:16], marker exists) is re-implemented by ``hooks/wiki-session.sh`` through
``hook_json.py`` (this module) and by ``extensions/wiki.ts`` (``stateLifecycleDir``);
``tests/test_state_layout.py`` and ``tests/state-layout-ts.mjs`` pin shared vectors.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

# The owners whose state lives outside the vault, i.e. the values a marker may record. The full owner list and the
# default belong to scripts/config_contract.py, the only reader of ``sync.owner`` (this module stays stdlib-only).
EXTERNAL_OWNERS = ("external", "none")
APP_DIR = "obsidian-second-brain"
VAULTS_DIR = "vaults"
MARKER_NAME = "vault.json"
SCHEMA_VERSION = 1
META_DIR = ".vault-meta"
MAX_MARKER_BYTES = 64 * 1024

MISSING = "state-layout-missing"
UNEXPECTED = "state-layout-unexpected"
MISMATCH = "state-layout-mismatch"
UNSAFE = "state-layout-unsafe"
INVALID = "state-layout-invalid"

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class StateLayoutError(OSError):
    """A named, refusing condition of the state layout (``code`` is one of the ``state-layout-*`` codes)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class StateRootUnsafe(StateLayoutError):
    """The state root (``<state home>/obsidian-second-brain/...``) cannot be inspected safely: a symlinked or
    non-directory component, or a ``PermissionError``/other ``OSError`` while looking at it.

    ``obsidian-git`` never depends on that root, so ``agreement_message`` and ``resolve(..., tolerate_unsafe_root=True)``
    let it pass for that owner; ``external``/``none`` fail closed with ``state-layout-unsafe``.
    """


@dataclass(frozen=True)
class Layout:
    kind: str  # "vault-meta" or "external"
    vault: Path  # as given for vault-meta, canonical real path for external
    root: Path  # <vault>/.vault-meta, or the external state directory
    retrieval: Path
    lifecycle: Path
    marker: Path | None = None
    sync_owner: str | None = None  # the owner recorded in the marker (external only)

    @property
    def external(self) -> bool:
        return self.kind == "external"

    def chain(self, *subdirs: str) -> tuple[Path, ...]:
        """Directories whose symlink-freeness protects ``root/<subdirs>``, outermost first (for ``is_symlink`` guards)."""
        base = self.root
        parents = [base.parent.parent, base.parent, base] if self.external else [base]
        current = base
        for part in subdirs:
            current = current / part
            parents.append(current)
        return tuple(parents)


def vault_realpath(vault: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(vault))


def _digest(real: str) -> str:
    return hashlib.sha256(real.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def state_id(vault: str | os.PathLike[str]) -> str:
    """First 16 hex digits of SHA-256 over the UTF-8 bytes of the vault's canonical real path."""
    return _digest(vault_realpath(vault))


def state_home() -> Path:
    """``$XDG_STATE_HOME`` when absolute (the XDG rule), otherwise ``$HOME/.local/state``; symlinks above are followed."""
    configured = os.environ.get("XDG_STATE_HOME", "")
    base = configured if configured and os.path.isabs(configured) else os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(os.path.realpath(base))


def _root_for(real: str) -> Path:
    return state_home() / APP_DIR / VAULTS_DIR / _digest(real)


def external_root(vault: str | os.PathLike[str]) -> Path:
    """The external state directory this vault would use (it exists only after ``create_external``)."""
    return _root_for(vault_realpath(vault))


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except NotADirectoryError as exc:
        raise StateRootUnsafe(UNSAFE, f"state path component is not a directory: {path}") from exc
    except OSError as exc:
        raise StateRootUnsafe(UNSAFE, f"cannot inspect state path {path}: {exc}") from exc


def _refuse_symlink_chain(root: Path) -> bool:
    """Refuse a symlinked component from ``<state home>/obsidian-second-brain`` down. True when ``root`` exists."""
    for path in (root.parent.parent, root.parent, root):
        info = _lstat(path)
        if info is None:
            return False
        if stat.S_ISLNK(info.st_mode):
            raise StateRootUnsafe(UNSAFE, f"refusing symlinked state path: {path}")
        if not stat.S_ISDIR(info.st_mode):
            raise StateRootUnsafe(UNSAFE, f"state path is not a directory: {path}")
    return True


def _parse_marker(raw: bytes, marker: Path) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise StateLayoutError(INVALID, f"{marker} is not valid JSON") from exc
    if (not isinstance(value, dict) or value.get("schemaVersion") != SCHEMA_VERSION
            or not isinstance(value.get("vault"), str) or value.get("syncOwner") not in EXTERNAL_OWNERS):
        raise StateLayoutError(INVALID, f"{marker} is not a version-{SCHEMA_VERSION} state marker")
    return value


def _read_marker(root: Path, real: str | None = None) -> dict | None:
    """The validated marker of ``root``, None when absent. Refuses symlinks, and (given ``real``) a marker naming another vault."""
    if not _refuse_symlink_chain(root):
        return None
    marker = root / MARKER_NAME
    info = _lstat(marker)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise StateLayoutError(UNSAFE, f"state marker is not a regular file: {marker}")
    try:
        fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise StateLayoutError(UNSAFE, f"cannot read state marker {marker}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StateLayoutError(UNSAFE, f"state marker is not a regular file: {marker}")
        raw = os.read(fd, MAX_MARKER_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_MARKER_BYTES:
        raise StateLayoutError(INVALID, f"{marker} is too large")
    value = _parse_marker(raw, marker)
    if real is not None and value["vault"] != real:
        raise StateLayoutError(MISMATCH, f"{marker} belongs to {value['vault']!r}, not {real!r}; it was not changed")
    return value


def resolve(vault: str | os.PathLike[str], tolerate_unsafe_root: bool = False) -> Layout:
    """The state layout of ``vault``: ``external`` iff its marker exists, otherwise the unchanged ``.vault-meta``.

    An unsafe state root (``StateRootUnsafe``) raises, unless ``tolerate_unsafe_root``: then it reads as no marker.
    Only callers that ran ``agreement_message`` first (which refuses an unsafe root for ``external``/``none``) or
    that only read may pass it; ``obsidian-git`` state never depends on the state root.
    """
    real = vault_realpath(vault)
    root = _root_for(real)
    try:
        marker = _read_marker(root, real)
    except StateRootUnsafe:
        if not tolerate_unsafe_root:
            raise
        marker = None
    if marker is None:
        meta = Path(vault) / META_DIR
        return Layout("vault-meta", Path(vault), meta, meta / "retrieval", meta / "lifecycle")
    return Layout("external", Path(real), root, root / "retrieval", root / "lifecycle",
                  marker=root / MARKER_NAME, sync_owner=marker["syncOwner"])


def registered(vault: str | os.PathLike[str]) -> bool:
    """Whether a state marker names ``vault``, also under another spelling (the state id hashes the path text)."""
    if resolve(vault).external:
        return True
    base = state_home() / APP_DIR / VAULTS_DIR
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        return False
    for name in names:
        try:
            marker = _read_marker(base / name)
            if marker is not None and os.path.samefile(marker["vault"], vault):
                return True
        except (OSError, ValueError):
            continue  # another vault's unreadable marker, or its missing vault, says nothing about this one
    return False


def state_path(vault: str | os.PathLike[str], rel: str | os.PathLike[str]) -> Path:
    """Map a vault-relative default such as ``.vault-meta/retrieval/bm25.json`` to where this vault keeps it.

    An absolute path and anything outside ``.vault-meta`` are returned unchanged (joined to the vault when
    relative), so the obsidian-git result is exactly ``vault / rel``.
    """
    rel = Path(rel)
    if rel.is_absolute():
        return rel
    if rel.parts[:1] == (META_DIR,):
        layout = resolve(vault, tolerate_unsafe_root=True)
        if layout.external:
            return layout.root.joinpath(*rel.parts[1:])
    return Path(vault) / rel


def agreement_message(vault: str | os.PathLike[str], sync_owner: str) -> str | None:
    """``"<code>: <detail>"`` when the layout and the configured owner disagree, else None."""
    try:
        layout = resolve(vault)
    except StateRootUnsafe as exc:
        return str(exc) if sync_owner in EXTERNAL_OWNERS else None  # obsidian-git does not depend on the state root
    except StateLayoutError as exc:
        return str(exc)
    if sync_owner in EXTERNAL_OWNERS and not layout.external:
        return (f"{MISSING}: sync.owner is \"{sync_owner}\" but this vault has no external state layout "
                f"({external_root(vault) / MARKER_NAME} does not exist); refusing to write state into the vault")
    if sync_owner not in EXTERNAL_OWNERS and layout.external:
        return (f"{UNEXPECTED}: sync.owner is \"{sync_owner}\" but this vault has an external state layout "
                f"({layout.marker}, syncOwner \"{layout.sync_owner}\"); align sync.owner with it")
    return None


def _open_chain(path: Path, create: bool) -> int:
    """Open ``path`` (already canonical) component by component without following symlinks; mkdir 0700 when ``create``."""
    fd = os.open(path.anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_root(layout: Layout, create: bool = True) -> int:
    """Directory fd of an external layout's root, refusing symlinked components."""
    if not layout.external:
        raise StateLayoutError(INVALID, "only an external state layout has a state root")
    try:
        return _open_chain(layout.root, create)
    except OSError as exc:
        raise StateLayoutError(UNSAFE, f"unsafe or unavailable state directory {layout.root}: {exc}") from exc


def _marker_bytes(real: str, sync_owner: str) -> bytes:
    return (json.dumps({"schemaVersion": SCHEMA_VERSION, "vault": real, "syncOwner": sync_owner},
                       separators=(",", ":")) + "\n").encode("ascii")


def create_external(vault: str | os.PathLike[str], sync_owner: str) -> Layout:
    """Create the external state directory (0700) and its marker (0600, atomically). Idempotent when identical.

    A marker that names another vault is refused with ``state-layout-mismatch`` and never overwritten. A marker
    for the same vault with the other external owner is replaced atomically.
    """
    if sync_owner not in EXTERNAL_OWNERS:
        raise StateLayoutError("sync-owner-invalid", f"{sync_owner!r} does not use an external state layout")
    real = vault_realpath(vault)
    root = _root_for(real)
    _refuse_symlink_chain(root)
    existing = _read_marker(root, real)
    if existing is not None and existing["syncOwner"] == sync_owner:
        return resolve(vault)
    fd = _open_chain(root, True) if existing is None else _open_chain(root, False)
    name = f".{MARKER_NAME}.{uuid.uuid4().hex}.tmp"
    try:
        tmp = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=fd)
        try:
            data = memoryview(_marker_bytes(real, sync_owner))
            while data:
                data = data[os.write(tmp, data):]
            os.fsync(tmp)
        finally:
            os.close(tmp)
        try:
            if existing is None:
                try:
                    os.link(name, MARKER_NAME, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    # A concurrent creator won; accept it only when it is exactly our marker.
                    winner = _read_marker(root, real)
                    if winner is None or winner["syncOwner"] != sync_owner:
                        raise StateLayoutError(INVALID, f"{root / MARKER_NAME} appeared concurrently with other contents") from None
            else:
                os.replace(name, MARKER_NAME, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(fd)
    return resolve(vault)


# -- read-only advisories (doctor): nothing below writes, repairs or deletes --------------------------------------

SCAN_LIMIT = 200  # state directories inspected per scan; the rest is reported as truncated
LEGACY_META_NAMES = ("retrieval", "lifecycle")  # plus every ``okf-index-ownership.*``; lint-allowlist.* is user-authored


def orphaned_state(limit: int = SCAN_LIMIT) -> dict:
    """Read-only scan of ``<state home>/obsidian-second-brain/vaults/*/vault.json`` for vaults whose recorded path is not found.

    ``orphaned`` lists ``{id, vault, syncOwner}`` for each marker whose recorded vault path does not exist (the vault may
    have been moved, renamed, or sit on an unmounted drive, so the entry is not proof that the vault is gone).
    A symlinked state directory or marker is listed in ``symlinked`` and never followed; entries that cannot be
    read or validated are only counted in ``unreadable``. At most ``limit`` entries are inspected (``truncated``).
    """
    base = state_home() / APP_DIR / VAULTS_DIR
    report: dict = {"directory": str(base), "scanned": 0, "orphaned": [], "symlinked": [], "unreadable": 0, "truncated": False}
    try:
        for path in (base.parent, base):
            info = _lstat(path)
            if info is None:
                return report
            if stat.S_ISLNK(info.st_mode):
                report["symlinked"].append(path.name)
                return report
            if not stat.S_ISDIR(info.st_mode):
                report["unreadable"] += 1
                return report
        names = sorted(os.listdir(base))
    except (OSError, StateLayoutError):
        report["unreadable"] += 1
        return report
    for name in names:
        if report["scanned"] >= limit:
            report["truncated"] = True
            break
        report["scanned"] += 1
        entry = base / name
        try:
            info = os.lstat(entry)
            if stat.S_ISLNK(info.st_mode):
                report["symlinked"].append(name)
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            marker = entry / MARKER_NAME
            marker_info = _lstat(marker)
            if marker_info is None:
                continue
            if stat.S_ISLNK(marker_info.st_mode):
                report["symlinked"].append(f"{name}/{MARKER_NAME}")
                continue
            value = _read_marker(entry)
            if value is None:
                continue
            recorded = value["vault"]
            if not os.path.isabs(recorded) or "\0" in recorded:
                report["unreadable"] += 1
            elif not os.path.exists(recorded):
                report["orphaned"].append({"id": name, "vault": recorded, "syncOwner": value["syncOwner"]})
        except (OSError, StateLayoutError):
            report["unreadable"] += 1
    return report


def legacy_vault_meta(vault: str | os.PathLike[str], limit: int = SCAN_LIMIT) -> list[str]:
    """Names in ``<vault>/.vault-meta`` that package-derived state (``retrieval``, ``lifecycle``, ``okf-index-ownership.*``) left.

    Read-only. A symlinked ``.vault-meta`` is not followed (nothing is reported); the user-authored
    ``lint-allowlist.*`` files and anything else are ignored.
    """
    meta = Path(vault) / META_DIR
    try:
        if not stat.S_ISDIR(os.lstat(meta).st_mode):
            return []
        names = sorted(os.listdir(meta))[:limit]
    except OSError:
        return []
    return [name for name in names if name in LEGACY_META_NAMES or name.startswith("okf-index-ownership.")]
