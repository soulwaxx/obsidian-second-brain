#!/usr/bin/env python3
"""Read-only checks for a vault that lives in a cloud-drive folder (Google Drive for desktop, macOS File Provider).

Two drive behaviours matter, and both are only reported, never repaired:

* when one file changes in two places the drive keeps both and names the second ``page (1).md``
  (``conflict_copies``, ``conflict_copy_pages``);
* in streaming mode a file can be an online-only placeholder; on macOS ``os.lstat`` reports it with the
  ``SF_DATALESS`` flag and, unlike opening it, does not download it (``online_only_pages``).

Pages are enumerated by ``bm25_sources.scan`` (the retrieval index's own walk: descriptor-bound, no symlink
followed, dot-directories and reserved names skipped, files stat-ed and never opened), so these checks see
exactly the pages search sees. Nothing here writes, opens a page, or changes retrieval, search or heal.
This lives next to its two callers (``obsidian-second-brain.py`` doctor and ``wiki_lifecycle.py`` finalize)
because it needs ``bm25_sources``, which ``okf_mw/state_layout.py`` (stdlib-only, no scripts dependency) cannot import.
"""
from __future__ import annotations

import os
from pathlib import Path
import posixpath
import re
import stat
import sys

import bm25_sources
from module_loading import load_source

LIMIT = 200  # entries listed per scan; the rest is only counted and reported as truncated
SF_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)
# Same reserved names as the BM25 source scan (scripts/bm25-index.py RESERVED).
_RESERVED = {"index.md", "log.md", "_plan.md"}
_CONFLICT_NAME = re.compile(r"(?P<base>.+) \((?P<n>[0-9]+)\)\.md", re.IGNORECASE)


def _path_identity():
    """The middleware's name comparison, loaded on use: wiki_lifecycle.py imports this module and runs without okf_mw."""
    return load_source("drive_hygiene_paths",
                       str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw/okf_paths.py")).path_identity


def conflict_base(name: str) -> str | None:
    """``"page.md"`` for a file name like ``page (1).md``, otherwise None (the base's existence is not checked)."""
    match = _CONFLICT_NAME.fullmatch(name)
    return f"{match['base']}.md" if match else None


def _result(entries: list[str]) -> dict:
    return {"entries": entries[:LIMIT], "count": len(entries), "truncated": len(entries) > LIMIT}


def _pages(vault: str | os.PathLike[str]) -> list[str]:
    """Vault-relative ``wiki/...`` Markdown pages; empty when the wiki cannot be walked safely."""
    try:
        return list(bm25_sources.scan(Path(vault), _RESERVED))
    except (OSError, ValueError):
        return []


def conflict_copies(vault: str | os.PathLike[str]) -> dict:
    """Pages under ``<vault>/wiki`` named ``<base> (<n>).md`` whose ``<base>.md`` exists in the same directory.

    ``{"entries": sorted vault-relative paths (first 200), "count": all matches, "truncated": bool}``.
    """
    path_identity = _path_identity()
    pages = _pages(vault)
    present = {path_identity(page) for page in pages}
    found = []
    for page in sorted(pages):
        directory, name = posixpath.split(page)
        base = conflict_base(name)
        if base and path_identity(posixpath.join(directory, base)) in present:
            found.append(page)
    return _result(found)


def conflict_copy_pages(vault: str | os.PathLike[str], pages: list[str]) -> list[str]:
    """The given vault-relative pages that look like conflict copies (name pattern and an existing base page).

    Lists only the folders of the pages whose name matches; no directory walk, so finalize can call it per run.
    """
    found = []
    for page in sorted(set(pages)):
        directory, name = posixpath.split(page)
        base = conflict_base(name)
        if not base:
            continue
        path_identity = _path_identity()
        try:
            with os.scandir(Path(vault) / directory) as entries:
                if any(path_identity(entry.name) == path_identity(base) and entry.is_file(follow_symlinks=False)
                       for entry in entries):
                    found.append(page)
        except OSError:
            continue
    return found


def online_only_pages(vault: str | os.PathLike[str]) -> dict | None:
    """Pages under ``<vault>/wiki`` that are online-only placeholders (macOS ``SF_DATALESS``), or None off macOS.

    Pages are only ``os.lstat``-ed, never opened, so nothing is downloaded. Result shape as ``conflict_copies``.
    """
    if sys.platform != "darwin":
        return None
    root = Path(vault)
    found = []
    for page in sorted(_pages(vault)):
        try:
            flags = getattr(os.lstat(root / page), "st_flags", 0)
        except OSError:
            continue
        if flags & SF_DATALESS:
            found.append(page)
    return _result(found)
