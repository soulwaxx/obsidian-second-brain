"""Descriptor-bound discovery and reads of original BM25 source pages."""
from __future__ import annotations

import os
from pathlib import Path
import stat

try:
    from retrieval_reads import _open_root, _verify_root
except ImportError:
    from .retrieval_reads import _open_root, _verify_root


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def fingerprint(info: os.stat_result) -> list[int]:
    # ctime conservatively catches changes whose mtime, size and inode were restored.
    return [info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns]


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _open_directory(parent: int, name: str, expected: os.stat_result | None = None) -> tuple[int, os.stat_result]:
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if expected is not None and _identity(info) != _identity(expected):
            raise ValueError("wiki directory changed during discovery")
        return fd, info
    except BaseException:
        os.close(fd)
        raise


def _verify_directory(parent: int, name: str, fd: int, before: os.stat_result) -> None:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _identity(before) != _identity(os.fstat(fd)) or _identity(before) != _identity(current):
        raise ValueError("wiki directory changed during source access")


def _root(root: Path) -> tuple[Path, list[int]]:
    # Match retrieval_reads' handling of selected vault paths and platform aliases.
    canonical = Path(os.path.realpath(root))
    return canonical, _open_root(canonical)


def visible(name: str, reserved: set[str]) -> bool:
    return "\\" not in name and not name.startswith(".") and name.casefold() not in reserved


def scan(root: Path, reserved: set[str]) -> dict[str, list[int]]:
    """Stat visible Markdown pages without opening them; refuse unstable walks."""
    reserved = {name.casefold() for name in reserved}
    root, chain = _root(root)
    found: dict[str, list[int]] = {}
    try:
        def walk(parent: int, name: str, prefix: str, expected: os.stat_result | None = None) -> None:
            fd, before = _open_directory(parent, name, expected)
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if not visible(entry.name, reserved):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        path = f"{prefix}/{entry.name}"
                        if stat.S_ISDIR(info.st_mode):
                            walk(fd, entry.name, path, info)
                        elif stat.S_ISREG(info.st_mode) and entry.name.casefold().endswith(".md"):
                            found[path] = fingerprint(info)
                _verify_directory(parent, name, fd, before)
            finally:
                os.close(fd)

        walk(chain[-1], "wiki", "wiki")
        _verify_root(root, chain)
        return dict(sorted(found.items()))
    finally:
        for fd in reversed(chain):
            os.close(fd)


def read_source(root: Path, page: str, reserved: set[str]) -> tuple[bytes, list[int]]:
    """Read an eligible source while checking its identity and directory chain."""
    if not isinstance(page, str) or "\\" in page:
        raise ValueError("invalid wiki page path")
    parts = page.split("/")
    reserved = {name.casefold() for name in reserved}
    if (len(parts) < 2 or parts[0] != "wiki" or not parts[-1].casefold().endswith(".md")
            or any(not part or not visible(part, reserved) for part in parts)):
        raise ValueError("invalid or ineligible wiki page path")
    root, chain = _root(root)
    directories: list[tuple[int, str, int, os.stat_result]] = []
    try:
        parent = chain[-1]
        for name in parts[:-1]:
            fd, info = _open_directory(parent, name)
            directories.append((parent, name, fd, info))
            parent = fd
        fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("wiki source must be a regular file")
            chunks = []
            while True:
                block = os.read(fd, 1024 * 1024)
                if not block:
                    break
                chunks.append(block)
            after = os.fstat(fd)
            current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if _identity(before) != _identity(after) or _identity(after) != _identity(current):
                raise ValueError("wiki source changed while being read")
            for directory in reversed(directories):
                _verify_directory(*directory)
            _verify_root(root, chain)
            return b"".join(chunks), fingerprint(after)
        finally:
            os.close(fd)
    finally:
        for _, _, fd, _ in reversed(directories):
            os.close(fd)
        for fd in reversed(chain):
            os.close(fd)
