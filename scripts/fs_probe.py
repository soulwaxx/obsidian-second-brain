#!/usr/bin/env python3
"""Filesystem capability probe for a directory that may live on a File Provider folder.

The package's write paths assume POSIX behavior: `fcntl.flock`, `os.link` (no-replace publication),
`O_NOFOLLOW` with `dir_fd`, stable `st_dev`/`st_ino`, and atomic `os.replace`. This module measures
which of those hold under a given directory (for example a Google Drive for desktop folder).

It creates exactly one temporary subdirectory (`.osb-fs-probe-<pid>-<random>`) inside the directory,
does all work there, and removes it in a `finally` block. Nothing else is written under the directory.
Each check is independent: an OSError in one check is recorded for that check and never aborts the others.

Usage: python3 scripts/fs_probe.py --dir <path>
"""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Callable

try:
    import fcntl
except ImportError:  # no POSIX advisory locks on this platform
    fcntl = None

SCHEMA_VERSION = 1
FLOCK_CHILD_TIMEOUT_SECONDS = 5
SF_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)

# Reports whether a second process can take the lock: "blocked", "acquired" or "error:<errno name>".
FLOCK_CHILD = """
import errno, fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("acquired")
except BlockingIOError:
    print("blocked")
except OSError as exc:
    print("error:" + errno.errorcode.get(exc.errno, str(exc.errno)))
"""


class ProbeError(Exception):
    """The directory cannot be probed (missing, not a directory, a symlink, or not writable)."""


CheckResult = tuple["bool | None", str]


def describe_oserror(exc: OSError) -> str:
    name = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno is not None else type(exc).__name__
    return f"{name}: {exc.strerror or exc}"


def run_check(check: Callable[[], CheckResult]) -> dict[str, Any]:
    try:
        ok, detail = check()
    except OSError as exc:
        ok, detail = False, describe_oserror(exc)
    return {"ok": ok, "detail": detail}


def write_file(path: str, data: bytes = b"probe") -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def read_file(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def exists(path: str) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def check_exclusive_create(work: str) -> CheckResult:
    path = os.path.join(work, "exclusive")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return True, "O_CREAT|O_EXCL created the file; a second identical open raised FileExistsError"
    return False, "a second O_CREAT|O_EXCL open of an existing name succeeded"


def check_hard_link(work: str) -> CheckResult:
    source, linked = os.path.join(work, "link-a"), os.path.join(work, "link-b")
    write_file(source)
    os.link(source, linked)
    first, second = os.stat(source), os.stat(linked)
    if first.st_ino != second.st_ino:
        return False, f"link has a different st_ino ({first.st_ino} vs {second.st_ino})"
    if second.st_nlink != 2:
        return False, f"st_nlink is {second.st_nlink}, expected 2"
    try:
        os.link(source, linked)
    except FileExistsError:
        return True, "os.link shares st_ino with st_nlink 2 and refuses an existing name (FileExistsError)"
    return False, "os.link onto an existing name did not raise FileExistsError (replace semantics)"


def check_atomic_replace(work: str) -> CheckResult:
    target, temp = os.path.join(work, "replace-target"), os.path.join(work, "replace-tmp")
    write_file(target, b"old")
    write_file(temp, b"new")
    os.replace(temp, target)
    content = read_file(target)
    if content != b"new":
        return False, f"target holds {content!r} after os.replace, expected b'new'"
    if exists(temp):
        return False, "the temporary name still exists after os.replace"
    return True, "os.replace over an existing target stored the new bytes and removed the temporary name"


def check_inode_stable(work: str) -> CheckResult:
    target, temp, untouched = (os.path.join(work, name) for name in ("inode-target", "inode-tmp", "inode-untouched"))
    write_file(target, b"old")
    write_file(temp, b"new")
    write_file(untouched)
    before = os.stat(untouched)
    temp_ino = os.stat(temp).st_ino
    os.replace(temp, target)
    replaced = os.stat(target)
    if replaced.st_ino != temp_ino:
        return False, f"target st_ino {replaced.st_ino} differs from the replaced tmp file's {temp_ino}"
    again = os.stat(untouched)
    time.sleep(1)
    later, later_target = os.stat(untouched), os.stat(target)
    for label, stat_result in (("re-stat", again), ("after 1 s", later)):
        if (stat_result.st_dev, stat_result.st_ino) != (before.st_dev, before.st_ino):
            return False, f"untouched file identity changed on {label}: ({before.st_dev}, {before.st_ino}) -> ({stat_result.st_dev}, {stat_result.st_ino})"
    if (later_target.st_dev, later_target.st_ino) != (replaced.st_dev, replaced.st_ino):
        return False, "replaced target identity changed after 1 s"
    return True, "os.replace keeps the tmp file's st_ino; st_dev/st_ino of untouched and replaced files are unchanged after 1 s"


def check_no_follow_dir_fd(work: str) -> CheckResult:
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        return None, "O_NOFOLLOW/O_DIRECTORY are not available on this platform"
    if os.stat not in os.supports_dir_fd or os.open not in os.supports_dir_fd:
        return None, "dir_fd is not supported by os.open/os.stat on this platform"
    dir_fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("nofollow-file", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            os.write(fd, b"probe")
        finally:
            os.close(fd)
        fd = os.open("nofollow-file", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            content = os.read(fd, 16)
        finally:
            os.close(fd)
        if content != b"probe":
            return False, f"read {content!r} through dir_fd, expected b'probe'"
        if not stat.S_ISREG(os.stat("nofollow-file", dir_fd=dir_fd, follow_symlinks=False).st_mode):
            return False, "os.stat(dir_fd=, follow_symlinks=False) did not report a regular file"
        try:
            os.symlink("nofollow-file", "nofollow-link", dir_fd=dir_fd)
        except OSError as exc:
            return None, f"dir_fd create/read/stat passed; symlink creation was refused, so O_NOFOLLOW on a symlink was not tested ({describe_oserror(exc)})"
        if not stat.S_ISLNK(os.stat("nofollow-link", dir_fd=dir_fd, follow_symlinks=False).st_mode):
            return False, "os.stat(follow_symlinks=False) did not report the symlink as a symlink"
        try:
            os.close(os.open("nofollow-link", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd))
        except OSError as exc:
            return True, f"dir_fd create/read/stat work and O_NOFOLLOW refuses a symlink ({describe_oserror(exc)})"
        return False, "os.open with O_NOFOLLOW followed a symlink"
    finally:
        os.close(dir_fd)


def flock_child(path: str) -> str:
    try:
        result = subprocess.run([sys.executable, "-I", "-c", FLOCK_CHILD, path], capture_output=True, text=True,
                                timeout=FLOCK_CHILD_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"error:child timed out after {FLOCK_CHILD_TIMEOUT_SECONDS} s"
    return result.stdout.strip() or f"error:child exit {result.returncode}: {result.stderr.strip()[-200:]}"


def check_flock(work: str) -> CheckResult:
    if fcntl is None:
        return None, "fcntl is not available on this platform"
    path = os.path.join(work, "flock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = flock_child(path)
        fcntl.flock(fd, fcntl.LOCK_UN)
        released = flock_child(path)
    finally:
        os.close(fd)
    if held == "blocked" and released == "acquired":
        return True, "a second process got BlockingIOError while the parent held LOCK_EX and acquired it after LOCK_UN"
    return False, f"second process while held: {held}; after release: {released} (expected blocked, then acquired)"


def check_fsync_dir(work: str) -> CheckResult:
    fd = os.open(work, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return True, "os.fsync on a directory descriptor succeeded (F_FULLFSYNC is not exercised)"


def check_dataless_flag(work: str) -> CheckResult:
    if sys.platform != "darwin":
        return None, "st_flags/SF_DATALESS apply to macOS only"
    path = os.path.join(work, "dataless")
    write_file(path)
    info = os.stat(path)
    flags = getattr(info, "st_flags", None)
    if flags is None:
        return False, "st_flags is not available from os.stat"
    note = " This only verifies the flag is readable on a fresh local file, not that Drive placeholders set it."
    if flags & SF_DATALESS:
        return False, f"a freshly written file reports SF_DATALESS (st_flags {flags:#x})." + note
    return True, f"st_flags is readable ({flags:#x}) and SF_DATALESS is clear on a fresh file." + note


CHECKS: tuple[tuple[str, Callable[[str], CheckResult]], ...] = (
    ("exclusiveCreate", check_exclusive_create),
    ("hardLink", check_hard_link),
    ("atomicReplace", check_atomic_replace),
    ("inodeStableAcrossReplace", check_inode_stable),
    ("noFollowDirFd", check_no_follow_dir_fd),
    ("flockExclusive", check_flock),
    ("fsyncDir", check_fsync_dir),
    ("datalessFlag", check_dataless_flag),
)


def filesystem_info(path: str) -> dict[str, Any] | None:
    try:
        vfs, info = os.statvfs(path), os.stat(path)
    except OSError:
        return None
    return {"fsid": getattr(vfs, "f_fsid", None), "blockSize": vfs.f_bsize, "nameMax": vfs.f_namemax, "device": info.st_dev}


def validate_directory(directory: Path) -> None:
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        raise ProbeError(f"directory does not exist: {directory}") from None
    except OSError as exc:
        raise ProbeError(f"cannot inspect {directory}: {describe_oserror(exc)}") from None
    if stat.S_ISLNK(info.st_mode):
        raise ProbeError(f"refusing to probe a symlink: {directory}")
    if not stat.S_ISDIR(info.st_mode):
        raise ProbeError(f"not a directory: {directory}")


def probe(directory: Path) -> dict[str, Any]:
    """Measure filesystem capabilities under `directory`; raises ProbeError when it cannot be probed."""
    directory = Path(directory)
    validate_directory(directory)
    work = os.path.join(directory, f".osb-fs-probe-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        os.mkdir(work, 0o700)
    except OSError as exc:
        raise ProbeError(f"cannot create the probe subdirectory in {directory}: {describe_oserror(exc)}") from None
    checks: dict[str, Any] = {}
    filesystem = None
    try:
        filesystem = filesystem_info(work)
        for name, check in CHECKS:
            checks[name] = run_check(lambda check=check: check(work))
    finally:
        try:
            shutil.rmtree(work)
            cleanup = {"ok": True, "detail": "the temporary probe directory was removed"}
        except OSError as exc:
            cleanup = {"ok": False, "detail": f"could not remove {work}: {describe_oserror(exc)}"}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "directory": str(directory),
        "platform": sys.platform,
        "filesystem": filesystem,
        "checks": checks,
        "cleanup": cleanup,
        # A probe folder that could not be removed stays in the synced vault, so it fails the probe (its detail names the path).
        "allOk": cleanup["ok"] and all(result["ok"] for result in checks.values() if result["ok"] is not None),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe filesystem capabilities (locks, hard links, dir_fd, replace) under a directory. "
                                                 "Writes only a temporary subdirectory of --dir and removes it.")
    parser.add_argument("--dir", required=True, help="existing directory to probe (not a symlink)")
    args = parser.parse_args()
    try:
        result = probe(Path(args.dir))
    except ProbeError as exc:
        print(f"fs_probe: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["allOk"] else 1


if __name__ == "__main__":
    sys.exit(main())
