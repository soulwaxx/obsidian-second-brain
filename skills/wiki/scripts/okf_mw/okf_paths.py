#!/usr/bin/env python3
"""Shared path identity and reserved-path vocabulary for the OKF middleware.

Single source of truth for "which files under wiki/ are special". guard.py,
validate.py, and sync.py each render this one list so they cannot disagree.

OKF (v0.2 and v0.3) reserves exactly two filenames at any level: index.md (directory
listing) and log.md (update history). Everything else is a concept document.
The former toc.md whole-vault section map was a non-conformant extra file and
was retired in the v0.2 migration.

Reserved-file membership remains case-insensitive. Path identity is a separate
contract for downstream consumers; adding it does not migrate existing checks.
"""

import unicodedata


def path_identity(name: str) -> str:
    """Return NFC(name).casefold() for comparing names or relative paths.

    This accepts existing NFD spellings; retain the original spelling for I/O.
    It does not resolve separators, dot segments, symlinks, or filesystem aliases.
    """
    return unicodedata.normalize("NFC", name).casefold()


def is_valid_new_name(name: str) -> bool:
    """Whether a new component is NFC and contains no Unicode Cc controls.

    Apply only to newly created names, not existing NFD names. This is not a
    complete path or filename validator: callers retain their other checks.
    """
    return (unicodedata.normalize("NFC", name) == name
            and all(unicodedata.category(char) != "Cc" for char in name))

# Produced deterministically by sync.py. The agent must never create or
# overwrite these — a direct write is clobbered on the next sync.
GENERATED_WIKI_FILES = frozenset({"index.md"})

# Written by the lifecycle hook, append-at-top. Agent writes are guard-blocked;
# only the lifecycle hook may create or update the file.
APPEND_ONLY_WIKI_FILES = frozenset({"log.md"})

# Carry no concept frontmatter, so validate.py exempts them from the OKF
# page rules.
RESERVED_WIKI_FILES = GENERATED_WIKI_FILES | APPEND_ONLY_WIKI_FILES

# Hidden from generated index listings: the reserved files above plus
# scratch/authoring artifacts.
LISTING_SKIP_FILES = RESERVED_WIKI_FILES | {"_plan.md", "INSTRUCTIONS.md"}


def in_set(name: str, names) -> bool:
    """Case-insensitive membership test for a filename or wiki-relative path."""
    return name.casefold() in {n.casefold() for n in names}
