"""Bounded, read-only discovery of wiki page paths, independent of indexes."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import unicodedata

import retrieval_filters as filters
import retrieval_policy
import retrieval_reads as reads

MAX_ENTRIES = 10000
MAX_DEPTH = 32
MAX_PATH_CHARS = 1024
MAX_PAGE_BYTES = 48 * 1024
MAX_LIMIT = 100
MAX_FRONTMATTER_BYTES = 64 * 1024
_FIRST_READ_BYTES = 4096
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# The same delimiters as validate.py, over bytes, so a partial read can stop at the closing one.
_BOM = b"\xef\xbb\xbf"
_OPENING = re.compile(rb"---[ \t]*(?:\r\n?|\n)")
_CLOSING = re.compile(rb"(?:\r\n?|\n)---[ \t]*(?:\r\n?|\n)")


class CatalogError(ValueError):
    """Catalog request or discovery failed; messages do not include paths."""


class CatalogLimit(CatalogError):
    """The scan exceeded its fixed resource budget."""


class CatalogChanged(CatalogError):
    """The inventory changed or the continuation belongs to another snapshot."""


def _identity(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _prefix_parts(prefix: str) -> list[str]:
    if not isinstance(prefix, str) or len(prefix) > MAX_PATH_CHARS:
        raise CatalogError("invalid catalog prefix")
    parts = prefix.split("/")
    if (len(parts) > MAX_DEPTH + 1 or not filters.canonical_wiki_prefix(prefix)):
        raise CatalogError("invalid catalog prefix")
    return parts


def _discoverable(stream) -> bool:
    """Apply the page's retrieval policy, reading no further than its frontmatter.

    A page that may open a frontmatter block which does not close within
    MAX_FRONTMATTER_BYTES has an unknown policy, so it is left out.
    """
    data = b""
    for size in (_FIRST_READ_BYTES, MAX_FRONTMATTER_BYTES + 1 - _FIRST_READ_BYTES):
        data += stream.read(size)
        start = 0
        while data.startswith(_BOM, start):
            start += len(_BOM)
        opening = _OPENING.match(data, start)
        if opening:
            closing = _CLOSING.search(data, opening.end() - 1)  # the opening line's break may precede it
            if closing and closing.end() <= MAX_FRONTMATTER_BYTES:
                return retrieval_policy.discoverable(data[:closing.end()].decode("utf-8", errors="replace"))
        elif len(data) - start >= 3 and (b"\n" in data[start:] or b"\r" in data[start:] or not data.startswith(b"---", start)):
            return True  # no frontmatter block, so no declaration
    # Without a closing line in reach, only a page that was read completely can be judged.
    return (len(data) <= MAX_FRONTMATTER_BYTES
            and retrieval_policy.discoverable(data.decode("utf-8", errors="replace")))


def _visible_page(parent: int, name: str, expected: os.stat_result) -> bool:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except PermissionError:
        return False
    except FileNotFoundError:
        raise CatalogChanged("wiki changed during catalog scan") from None
    with os.fdopen(fd, "rb") as stream:
        if _stamp(os.fstat(fd)) != _stamp(expected):
            raise CatalogChanged("wiki changed during catalog scan")
        visible = _discoverable(stream)
        if _stamp(os.fstat(fd)) != _stamp(expected):
            raise CatalogChanged("wiki changed during catalog scan")
    return visible


def catalog(vault: Path, *, prefix: str = "wiki", limit: int = 10,
            offset: int = 0, expected_snapshot: str | None = None,
            visible_only: bool = False) -> dict:
    """Return sorted page paths and a snapshot-bound offset continuation.

    Prefix names an exact, visible directory under wiki. A scan limit or unsafe
    prefix fails closed; no partial inventory is returned. The snapshot binds the
    vault identity, prefix and returned paths, not page content.

    With ``visible_only``, which every user-facing catalog passes, pages whose
    retrieval policy makes them non-discoverable are absent from paths and
    pagination; their frontmatter is read for that. Internal callers need every
    page, so by default no page is opened.
    """
    parts = _prefix_parts(prefix)
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise CatalogError("invalid catalog limit")
    if type(offset) is not int or not 0 <= offset <= MAX_ENTRIES:
        raise CatalogError("invalid catalog offset")
    if expected_snapshot is not None and (not isinstance(expected_snapshot, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_snapshot)):
        raise CatalogError("invalid catalog snapshot")
    if offset and expected_snapshot is None:
        raise CatalogError("catalog continuation requires a snapshot")

    count = 0
    found: list[str] = []
    root_chain: list[int] = []

    def listing(fd: int) -> list[str]:
        nonlocal count
        before = _stamp(os.fstat(fd))
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise CatalogLimit("catalog scan limit exceeded; use a narrower prefix")
                names.append(entry.name)
        if _stamp(os.fstat(fd)) != before:
            raise CatalogChanged("wiki changed during catalog scan")
        return names

    def groups(names: list[str]) -> dict[str, int]:
        result: dict[str, int] = {}
        for name in names:
            key = _identity(name)
            result[key] = result.get(key, 0) + 1
        return result

    def open_child(parent: int, name: str, expected: os.stat_result) -> int:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
        if _stamp(os.fstat(fd)) != _stamp(expected):
            os.close(fd)
            raise CatalogChanged("wiki changed during catalog scan")
        return fd

    def walk(fd: int, path: str, depth: int) -> tuple[list, list]:
        before = _stamp(os.fstat(fd))
        directories = []
        terminals = []
        names = listing(fd)
        collisions = groups(names)
        for name in sorted(names):
            if not filters.visible_component(name) or collisions[_identity(name)] != 1:
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            # Include ineligible Markdown terminals: an external hardlink can
            # change their eligibility without changing this directory's stamp.
            if not stat.S_ISDIR(info.st_mode) and name.casefold().endswith(".md"):
                terminals.append((name, _stamp(info)))
            if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1 and name.casefold().endswith(".md"))):
                continue
            child_path = path + "/" + name
            if len(child_path) > MAX_PATH_CHARS:
                raise CatalogLimit("catalog path limit exceeded")
            if stat.S_ISDIR(info.st_mode):
                if depth >= MAX_DEPTH:
                    raise CatalogLimit("catalog depth limit exceeded")
                child = open_child(fd, name, info)
                try:
                    children = walk(child, child_path, depth + 1)
                    if _stamp(os.fstat(child)) != _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)):
                        raise CatalogChanged("wiki changed during catalog scan")
                    directories.append((name, _stamp(info), children))
                finally:
                    os.close(child)
            elif not visible_only or _visible_page(fd, name, info):
                found.append(child_path)
        if _stamp(os.fstat(fd)) != before:
            raise CatalogChanged("wiki changed during catalog scan")
        return directories, terminals

    def verify_directories(fd: int, tree: tuple[list, list]) -> None:
        # Reopen the bounded visited tree after the walk: a move from a finished
        # sibling to a later sibling must not publish both names as one snapshot.
        directories, terminals = tree
        for name, original in terminals:
            try:
                if _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != original:
                    raise CatalogChanged("wiki changed during catalog scan")
            except OSError:
                raise CatalogChanged("wiki changed during catalog scan") from None
        for name, original, children in directories:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if _stamp(info) != original:
                    raise CatalogChanged("wiki changed during catalog scan")
                child = open_child(fd, name, info)
                try:
                    verify_directories(child, children)
                    if (_stamp(os.fstat(child)) != original
                            or _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != original):
                        raise CatalogChanged("wiki changed during catalog scan")
                finally:
                    os.close(child)
            except OSError:
                raise CatalogChanged("wiki changed during catalog scan") from None

    try:
        root = Path(os.path.realpath(vault))
        root_chain = reads._open_root(root)
        root_fd = root_chain[-1]
        root_stamp = _stamp(os.fstat(root_fd))
        parent = root_fd
        opened: list[tuple[int, str, int, tuple[int, ...]]] = []
        try:
            for name in parts:
                names = listing(parent)
                matches = groups(names)
                if name not in names or matches.get(_identity(name)) != 1:
                    raise CatalogError("catalog prefix unavailable or unsafe")
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise CatalogError("catalog prefix unavailable or unsafe")
                child = open_child(parent, name, info)
                opened.append((parent, name, child, _stamp(info)))
                parent = child
            directories = walk(parent, prefix, len(parts) - 1)
            verify_directories(parent, directories)
            for parent_fd, name, child_fd, original in reversed(opened):
                if (_stamp(os.fstat(child_fd)) != original
                        or _stamp(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)) != original):
                    raise CatalogChanged("wiki changed during catalog scan")
            if _stamp(os.fstat(root_fd)) != root_stamp:
                raise CatalogChanged("wiki changed during catalog scan")
            reads._verify_root(root, root_chain)
        finally:
            for _, _, fd, _ in reversed(opened):
                os.close(fd)
        vault_info = os.fstat(root_fd)
        snapshot_input = [1, vault_info.st_dev, vault_info.st_ino, prefix, sorted(found)]
        snapshot = hashlib.sha256(json.dumps(snapshot_input, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
        if expected_snapshot is not None and snapshot != expected_snapshot:
            raise CatalogChanged("catalog snapshot changed")
        found.sort()
        if offset > len(found):
            raise CatalogError("invalid catalog offset")
        paths = []
        size = 0
        for path in found[offset:offset + limit]:
            encoded = len(json.dumps(path, ensure_ascii=True).encode("ascii")) + 1
            if size + encoded > MAX_PAGE_BYTES:
                break
            paths.append(path)
            size += encoded
        next_offset = offset + len(paths)
        return {"paths": paths, "snapshot": snapshot,
                "continuation": {"offset": next_offset, "expectedSnapshot": snapshot} if next_offset < len(found) else None}
    except CatalogError:
        raise
    except (OSError, ValueError, UnicodeError):
        raise CatalogError("catalog unavailable or unsafe") from None
    finally:
        for fd in reversed(root_chain):
            os.close(fd)
