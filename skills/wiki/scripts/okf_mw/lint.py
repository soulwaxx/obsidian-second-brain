"""Deterministic, read-only linting for an Obsidian wiki vault.

The public API has no process, network, cache, or write dependencies. Its only
clock input is the declared provenance audit date:

``lint_vault(root)``
    Return a JSON-serializable version 1 report for ``root/wiki``.

``render_markdown(report)``
    Render that report without adding volatile metadata.

The parser understands Obsidian wikilinks and embeds, common Markdown path
links, page aliases, heading and block fragments, and code spans/fences.  A
small allowlist may be placed at ``.vault-meta/lint-allowlist.json`` (a JSON
array, or an object with a ``dangling_links``-style array) or at
``.vault-meta/lint-allowlist.txt`` (one target or glob per line).

Frontmatter path fields (`resource`, `sources[].resource`, `superseded_by`,
`computation`, `executor.resource`, `attester.resource`) resolve by the OKF v0.3
rule (OKF §6, §6.2): no leading `/` is relative to the page's directory, a
leading `/` to the bundle root. While the bundle declares 0.2 or earlier (or
nothing) a bare value that resolves only from the bundle root is accepted
(§12.1) and reported under ``fallback_only_paths``; under 0.3 an unresolved
path is a ``dead_links`` entry like a body link. URIs, dot-paths such as
`.raw/agent-captures/<hash>` (outside the bundle, §3.2) and scope descriptors
are not links. A ``status`` outside `draft | stable | deprecated` (§5.4) is
reported under ``status_out_of_vocabulary``. Both are warnings: they never
count toward ``issues_found``. ``okf_upgrade_readiness`` reuses the same
helpers for ``doctor``.

This module never creates directories or files. Even its command-line entry
point writes only to stdout. Provenance freshness uses the explicit ``as_of``
date when supplied and the current UTC calendar date otherwise.
"""

from __future__ import annotations

import argparse
import fnmatch
import html
import importlib.util
import json
import os
import posixpath
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Iterable, Mapping, Sequence, cast

# Vendored from claude-obsidian v2.0.0 (claude_obsidian/lint_engine.py) with
# edits marked "OKF fork:", plus the v2.2.0 dot-directory walk prune backported
# below. Pure stdlib, performs zero writes. Upstream is
# https://github.com/AgriciDaniel/claude-obsidian (MIT, see LICENSE-claude-obsidian).
from json import loads as strict_json_loads

# Loaded from the sibling middleware directory when imported externally.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from okf_paths import path_identity
finally:
    sys.path.pop(0)

REPORT_VERSION = 1
ENGINE_VERSION = "1.1.1"
# OKF fork: OKF (v0.2 and v0.3) makes `type` the only required field (§4.1), not
# upstream's six-field baseline. `last_updated` stays a recommended producer
# extension the vault still authors, but lint no longer flags its absence.
REQUIRED_FRONTMATTER_FIELDS = ("type",)

# Obsidian resolves extensionless wikilinks to its note-like file types. Keep
# this list deliberately narrow: arbitrary attachments are normally linked
# with their extension, while Markdown, Canvas, and Bases are addressable by
# stem in the app.
_EXTENSIONLESS_WIKILINK_SUFFIXES = frozenset({".md", ".canvas", ".base"})

# OKF fork (backport of claude-obsidian v2.2.0): Obsidian hides every
# dot-prefixed folder from its own indexer (.obsidian, .vault-meta, and any
# user- or tool-created hidden directory such as a .raw ingest archive,
# .claude/.pi agent worktrees, or Obsidian's own .trash). The v2.0.0 vendor
# only skipped an explicit set, so a duplicate or archived page under a
# dot-prefixed folder still became a real link-resolution candidate — one
# healthy link then read as ambiguous_targets (and, on index pages,
# stale_index_entries). Prune all dot-prefixed directories, matching Obsidian,
# and keep only the two non-dot build dirs explicit. Add a name to the keeplist
# only for a confirmed, legitimate dot-prefixed vault-content directory that
# must still be walked; none is known today.
_IGNORED_WALK_DIRS = {
    "node_modules",
    "__pycache__",
}
_DOT_DIR_KEEPLIST: frozenset[str] = frozenset()
# OKF fork: files this vault generates rather than authors. OKF reserves
# exactly index.md (directory listing) and log.md (update history); both carry
# no concept frontmatter and are linked by nothing, and log.md's
# `## <ts> | <paths>` backbone is headings with no body by design. Kept as one
# set so the categories below agree.
_OKF_GENERATED_NAMES = {"index.md", "log.md"}

_ORPHAN_EXCLUDED_NAMES = {
    "_index.md",
    "index.md",
    "log.md",
    "hot.md",
    "overview.md",
    "dashboard.md",
    "wiki map.md",
    "getting-started.md",
}
_ALLOWLIST_JSON_NAMES = ("lint-allowlist.json", "wiki-lint.json", "lint.json")
_ALLOWLIST_KEYS = {
    "dangling_links",
    "allowed_dangling_links",
    "allowlisted_dangling_links",
    "allowlist",
    "dead_links",
}

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(?:[^\r\n]*)$")
_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
_BLOCK_ID_RE = re.compile(
    r"(?:^|[ \t])\^([A-Za-z0-9][A-Za-z0-9_-]*)[ \t]*$", re.MULTILINE
)
_WIKILINK_RE = re.compile(r"(?P<embed>!)?\[\[(?P<body>[^\]\r\n]+?)\]\]")
# CommonMark angle-bracket destinations may contain ")"; try them before the
# plain form, which stops at the first ")".
_MARKDOWN_LINK_RE = re.compile(
    r"(?P<embed>!)?\[(?P<label>(?:\\.|[^\\\]\r\n])*)\]\((?P<destination>"
    r"[ \t]*<[^<>\r\n]*>(?:[ \t]+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'))?[ \t]*"
    r"|[^\r\n)]*)\)"
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class _Frontmatter:
    present: bool
    fields: frozenset[str]
    aliases: tuple[str, ...]
    end_offset: int


@dataclass(frozen=True)
class _Page:
    path: str
    absolute: Path
    text: str
    masked: str
    frontmatter: _Frontmatter
    headings: frozenset[tuple[str, ...]]
    block_ids: frozenset[str]
    is_wiki_page: bool


@dataclass(frozen=True)
class _Target:
    path: str
    absolute: Path
    page: _Page | None

    @property
    def is_markdown(self) -> bool:
        return self.path.casefold().endswith(".md")

    @property
    def without_link_suffix(self) -> str | None:
        suffix = PurePosixPath(self.path).suffix
        if suffix.casefold() not in _EXTENSIONLESS_WIKILINK_SUFFIXES:
            return None
        return self.path[: -len(suffix)]


@dataclass(frozen=True)
class _Link:
    source: str
    line: int
    target: str
    file_part: str
    fragment: str | None
    fragment_kind: str | None
    syntax: str
    markdown_relative: bool


def _path_sort_key(value: str) -> tuple[str, str]:
    return value.casefold(), value


def _entry_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    source = str(entry.get("source", entry.get("path", "")))
    return (
        source.casefold(),
        source,
        int(entry.get("line", 0)),
        str(
            entry.get("target", entry.get("heading", entry.get("basename", "")))
        ).casefold(),
        str(entry.get("target", entry.get("heading", entry.get("basename", "")))),
    )


def _parse_frontmatter(text: str) -> _Frontmatter:
    validator = _validator()
    span, error = validator._frontmatter_offsets(text)
    if span is None:
        return _Frontmatter(False, frozenset(), (), 0)
    end = span[2]
    data, error = validator._parse_frontmatter_yaml(text)
    if error or not isinstance(data, dict):
        return _Frontmatter(True, frozenset(), (), end)
    fields = frozenset(key.casefold() for key in data if isinstance(key, str))
    aliases = []
    for key in ("alias", "aliases"):
        value = data.get(key)
        if isinstance(value, str):
            aliases.append(value)
        elif isinstance(value, list):
            aliases.extend(item for item in value if isinstance(item, str))
    return _Frontmatter(True, fields, tuple(sorted(set(aliases), key=_path_sort_key)), end)


def _mask_range(blocked: list[bool], start: int, end: int) -> None:
    for index in range(max(start, 0), min(end, len(blocked))):
        blocked[index] = True


def _mask_markdown_code(text: str, frontmatter_end: int = 0) -> str:
    """Replace frontmatter and code with spaces while preserving newlines."""

    blocked = [False] * len(text)
    if frontmatter_end:
        _mask_range(blocked, 0, frontmatter_end)
    for comment in _HTML_COMMENT_RE.finditer(text):
        _mask_range(blocked, comment.start(), comment.end())

    in_fence: tuple[str, int] | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        if in_fence is None:
            match = _FENCE_OPEN_RE.match(content)
            if match:
                marker = match.group(1)
                in_fence = (marker[0], len(marker))
                _mask_range(blocked, offset, offset + len(line))
        else:
            marker_char, minimum = in_fence
            close_re = re.compile(
                rf"^[ ]{{0,3}}{re.escape(marker_char)}{{{minimum},}}[ \t]*$"
            )
            _mask_range(blocked, offset, offset + len(line))
            if close_re.match(content):
                in_fence = None
        offset += len(line)

    # CommonMark code spans use matching-length backtick runs.  An unmatched
    # run is ordinary text and must not suppress links after it.
    index = 0
    while index < len(text):
        if blocked[index] or text[index] != "`":
            index += 1
            continue
        run_end = index + 1
        while run_end < len(text) and not blocked[run_end] and text[run_end] == "`":
            run_end += 1
        run_length = run_end - index
        search = run_end
        closer = -1
        while search < len(text):
            if blocked[search] or text[search] != "`":
                search += 1
                continue
            candidate_end = search + 1
            while (
                candidate_end < len(text)
                and not blocked[candidate_end]
                and text[candidate_end] == "`"
            ):
                candidate_end += 1
            if candidate_end - search == run_length:
                closer = candidate_end
                break
            search = candidate_end
        if closer >= 0:
            _mask_range(blocked, index, closer)
            index = closer
        else:
            index = run_end

    return "".join(
        "\n"
        if char == "\n"
        else ("\r" if char == "\r" else " ")
        if blocked[index]
        else char
        for index, char in enumerate(text)
    )


def _normalize_heading(value: str) -> str:
    value = html.unescape(urllib.parse.unquote(value))
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[*_~`]+", "", value)
    value = re.sub(r"[ \t]+#+[ \t]*$", "", value)
    value = re.sub(r"[ \t]+\^[A-Za-z0-9][A-Za-z0-9_-]*[ \t]*$", "", value)
    return " ".join(value.split()).casefold()


def _page_metadata(path: Path, relative: str, wiki_prefix: str) -> _Page:
    text = path.read_text(encoding="utf-8-sig")
    frontmatter = _parse_frontmatter(text)
    masked = _mask_markdown_code(text, frontmatter.end_offset)
    heading_names: set[tuple[str, ...]] = set()
    hierarchy: list[tuple[int, str]] = []
    for match in _ATX_HEADING_RE.finditer(masked):
        level = len(match.group(1))
        name = _normalize_heading(match.group(2))
        if not name:
            continue
        while hierarchy and hierarchy[-1][0] >= level:
            hierarchy.pop()
        hierarchy.append((level, name))
        heading_names.add((name,))
        for start in range(len(hierarchy)):
            heading_names.add(tuple(item[1] for item in hierarchy[start:]))
    headings = frozenset(heading_names)
    block_ids = frozenset(
        match.group(1).casefold() for match in _BLOCK_ID_RE.finditer(masked)
    )
    is_wiki = relative == wiki_prefix or relative.startswith(f"{wiki_prefix}/")
    return _Page(
        path=relative,
        absolute=path,
        text=text,
        masked=masked,
        frontmatter=frontmatter,
        headings=headings,
        block_ids=block_ids,
        is_wiki_page=is_wiki,
    )


def _walk_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirnames[:] = sorted(
            (
                name
                for name in dirnames
                if name not in _IGNORED_WALK_DIRS
                and not (name.startswith(".") and name not in _DOT_DIR_KEEPLIST)
                and not (current_path / name).is_symlink()
            ),
            key=lambda value: (value.casefold(), value),
        )
        for filename in sorted(filenames, key=lambda value: (value.casefold(), value)):
            path = current_path / filename
            if path.is_symlink() or not path.is_file():
                continue
            files.append(path)
    return sorted(
        files, key=lambda path: _path_sort_key(path.relative_to(root).as_posix())
    )


def _wiki_location(root: Path) -> tuple[Path, str]:
    candidate = root / "wiki"
    if candidate.is_dir() and not candidate.is_symlink():
        return candidate, "wiki"
    if root.name.casefold() == "wiki" and root.is_dir():
        return root, "."
    return candidate, "wiki"


def _split_fragment(target: str) -> tuple[str, str | None, str | None]:
    delimiter = -1
    escaped = False
    for index, char in enumerate(target):
        if char == "\\" and not escaped:
            escaped = True
            continue
        if char == "#" and not escaped:
            delimiter = index
            break
        escaped = False
    if delimiter < 0:
        return target, None, None
    file_part = target[:delimiter]
    fragment = target[delimiter + 1 :].strip()
    if fragment.startswith("^"):
        return file_part, fragment[1:], "block"
    return file_part, fragment, "heading"


def _unescape_wikilink(value: str) -> str:
    return re.sub(r"\\([\\|#\[\]])", r"\1", value)


def _wikilink_target(body: str) -> str:
    # In Markdown tables Obsidian aliases are commonly written ``\|``.  The
    # backslash escapes the table delimiter, not the wikilink alias separator.
    pipe = body.find("|")
    if pipe < 0:
        target = body
    else:
        target = body[:pipe]
        if target.endswith("\\"):
            target = target[:-1]
    return _unescape_wikilink(target.strip())


def _markdown_destination(value: str) -> str:
    value = value.strip()
    if value.startswith("<") and ">" in value:
        return value[1 : value.find(">")].strip()
    title = re.match(r"^(.*?)[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\))[ \t]*$", value)
    if title:
        value = title.group(1)
    return value.strip()


def _parse_links(page: _Page) -> list[_Link]:
    links: list[_Link] = []
    occupied: list[tuple[int, int]] = []
    for match in _WIKILINK_RE.finditer(page.masked):
        raw_target = _wikilink_target(match.group("body"))
        if not raw_target:
            continue
        file_part, fragment, fragment_kind = _split_fragment(raw_target)
        syntax = "embed" if match.group("embed") else "wikilink"
        links.append(
            _Link(
                source=page.path,
                line=page.masked.count("\n", 0, match.start()) + 1,
                target=raw_target,
                file_part=file_part,
                fragment=fragment,
                fragment_kind=fragment_kind,
                syntax=syntax,
                markdown_relative=False,
            )
        )
        occupied.append(match.span())

    # Both regex iterators produce ordered, non-overlapping spans. Advance past
    # each wiki span once rather than rechecking every earlier span per link.
    occupied_index = 0
    for match in _MARKDOWN_LINK_RE.finditer(page.masked):
        while occupied_index < len(occupied) and occupied[occupied_index][1] <= match.start():
            occupied_index += 1
        if occupied_index < len(occupied) and occupied[occupied_index][0] <= match.start():
            continue
        destination = _markdown_destination(match.group("destination"))
        if (
            not destination
            or destination.startswith("//")
            or _URI_SCHEME_RE.match(destination)
        ):
            continue
        raw_file_part, raw_fragment, fragment_kind = _split_fragment(destination)
        file_part = urllib.parse.unquote(raw_file_part)
        fragment = raw_fragment
        decoded = file_part + (f"#{urllib.parse.unquote(fragment)}" if fragment is not None else "")
        syntax = "markdown-embed" if match.group("embed") else "markdown-link"
        links.append(
            _Link(
                source=page.path,
                line=page.masked.count("\n", 0, match.start()) + 1,
                target=decoded,
                file_part=file_part,
                fragment=fragment,
                fragment_kind=fragment_kind,
                syntax=syntax,
                markdown_relative=True,
            )
        )

    return sorted(
        links,
        key=lambda link: (
            link.line,
            link.target.casefold(),
            link.target,
            link.syntax,
        ),
    )


class _Resolver:
    def __init__(self, targets: Sequence[_Target], wiki_prefix: str) -> None:
        self.targets = tuple(targets)
        self.wiki_prefix = wiki_prefix
        self.by_full: dict[str, list[_Target]] = {}
        self.by_without_link_suffix: dict[str, list[_Target]] = {}
        self.by_basename: dict[str, list[_Target]] = {}
        self.by_alias: dict[str, list[_Target]] = {}
        self.by_suffix: dict[str, list[_Target]] = {}
        for target in self.targets:
            full = path_identity(target.path)
            # Index precisely the suffixes accepted by the former endswith
            # scan, at path separators, for both full and extensionless names.
            names = (full, path_identity(target.without_link_suffix)) if target.without_link_suffix is not None else (full,)
            for name in names:
                for index, character in enumerate(name):
                    if character == "/":
                        self.by_suffix.setdefault(name[index + 1:], []).append(target)
            self.by_full.setdefault(full, []).append(target)
            name = PurePosixPath(target.path).name
            self.by_basename.setdefault(path_identity(name), []).append(target)
            without_link_suffix = target.without_link_suffix
            if without_link_suffix is not None:
                self.by_without_link_suffix.setdefault(
                    path_identity(without_link_suffix), []
                ).append(target)
                stem = PurePosixPath(without_link_suffix).name
                self.by_basename.setdefault(path_identity(stem), []).append(target)
            if target.page:
                for alias in target.page.frontmatter.aliases:
                    self.by_alias.setdefault(path_identity(alias), []).append(target)

    @staticmethod
    def _deduplicate(candidates: Iterable[_Target]) -> list[_Target]:
        by_path: dict[str, _Target] = {}
        for candidate in candidates:
            by_path[candidate.path] = candidate
        return sorted(by_path.values(), key=lambda item: _path_sort_key(item.path))

    def _exact(self, query: str) -> list[_Target]:
        normalized = posixpath.normpath(query.replace("\\", "/")).lstrip("/")
        if normalized in {"", "."}:
            return []
        candidates: list[_Target] = []
        candidates.extend(self.by_full.get(path_identity(normalized), ()))
        candidates.extend(self.by_without_link_suffix.get(path_identity(normalized), ()))
        return self._deduplicate(candidates)

    def resolve(self, link: _Link) -> list[_Target]:
        raw = link.file_part.strip()
        if not link.markdown_relative:
            raw = urllib.parse.unquote(raw)
        raw = raw.replace("\\", "/")
        if not raw:
            return self._exact(link.source)

        raw = raw.lstrip("/")
        # A trailing slash denotes a directory link. OKF represents a directory
        # by its generated index.md (the progressive-disclosure listing), so
        # `concepts/` resolves to `concepts/index.md` — the form sync.py emits
        # for every subdirectory. Without this, every generated directory link
        # reads as a dead link.
        if raw.endswith("/"):
            raw += "index.md"
        source_dir = posixpath.dirname(link.source)
        query_options: list[str] = []
        if link.markdown_relative or raw.startswith(("./", "../")):
            query_options.append(posixpath.normpath(posixpath.join(source_dir, raw)))
        query_options.append(posixpath.normpath(raw))
        if self.wiki_prefix != "." and not raw.casefold().startswith("wiki/"):
            query_options.append(
                posixpath.normpath(posixpath.join(self.wiki_prefix, raw))
            )

        for query in query_options:
            exact = self._exact(query)
            if exact:
                return exact

        if "/" not in raw:
            candidates: list[_Target] = []
            candidates.extend(self.by_basename.get(path_identity(raw), ()))
            candidates.extend(self.by_alias.get(path_identity(raw), ()))
            return self._deduplicate(candidates)

        suffix = path_identity(posixpath.normpath(raw))
        return self._deduplicate(self.by_suffix.get(suffix, ()))


def _allowlist_values(data: Any) -> list[str]:
    if isinstance(data, list):
        return [
            value.strip() for value in data if isinstance(value, str) and value.strip()
        ]
    if not isinstance(data, dict):
        return []
    values: list[str] = []
    for key, value in data.items():
        if str(key).casefold() in _ALLOWLIST_KEYS:
            values.extend(_allowlist_values(value))
    return values


def _load_allowlist(root: Path) -> tuple[tuple[str, ...], list[dict[str, str]]]:
    meta = root / ".vault-meta"
    patterns: list[str] = []
    errors: list[dict[str, str]] = []
    try:
        meta.lstat()
    except FileNotFoundError:
        return (), []
    except OSError as exc:
        return (), [
            {
                "path": ".vault-meta",
                "message": f"cannot inspect allowlist directory: {exc.__class__.__name__}",
            }
        ]
    if meta.is_symlink() or not meta.is_dir():
        return (), [
            {
                "path": ".vault-meta",
                "message": "allowlist directory must be a non-symlink directory",
            }
        ]
    reader = _transaction_reader()
    for filename in _ALLOWLIST_JSON_NAMES:
        relative = f".vault-meta/{filename}"
        try:
            raw = reader(root, relative, limit=1024 * 1024)
            if raw is None:
                continue
            data = strict_json_loads(raw.decode("utf-8"))
        except Exception as exc:
            errors.append(
                {
                    "path": relative,
                    "message": f"invalid allowlist JSON: {exc.__class__.__name__}",
                }
            )
            continue
        patterns.extend(_allowlist_values(data))

    text_path = meta / "lint-allowlist.txt"
    try:
        raw_text = reader(root, ".vault-meta/lint-allowlist.txt", limit=1024 * 1024)
        if raw_text is not None:
            for line in raw_text.decode("utf-8").splitlines():
                value = line.strip()
                if value and not value.startswith("#"):
                    patterns.append(value)
    except Exception as exc:
        errors.append(
            {
                "path": text_path.relative_to(root).as_posix(),
                "message": f"invalid allowlist text: {exc.__class__.__name__}",
            }
        )
    return tuple(sorted(set(patterns), key=_path_sort_key)), sorted(
        errors, key=_entry_sort_key
    )


def _is_allowlisted(link: _Link, patterns: Sequence[str]) -> bool:
    values = {
        path_identity(link.target.strip()),
        path_identity(link.file_part.strip()),
    }
    suffix = PurePosixPath(link.file_part.strip()).suffix
    if suffix.casefold() in _EXTENSIONLESS_WIKILINK_SUFFIXES:
        values.add(path_identity(link.file_part[: -len(suffix)].strip()))
    for pattern in patterns:
        normalized = pattern.strip()
        if normalized.startswith("[[") and normalized.endswith("]]"):
            normalized = _wikilink_target(normalized[2:-2])
        normalized = path_identity(normalized)
        if any(fnmatch.fnmatchcase(value, normalized) for value in values):
            return True
    return False


def _fragment_error(link: _Link, target: _Target) -> str | None:
    if link.fragment is None:
        return None
    if target.page is None:
        return None  # Attachment fragment syntax is owned by its viewer.
    if link.fragment_kind == "block":
        if urllib.parse.unquote(link.fragment).casefold() not in target.page.block_ids:
            return "block-not-found"
        return None
    if tuple(_normalize_heading(part) for part in re.split(r"(?<!\\)#", link.fragment)) not in target.page.headings:
        return "heading-not-found"
    return None


def _empty_sections(page: _Page) -> list[dict[str, Any]]:
    headings: list[tuple[int, int, int, str]] = []
    for match in _ATX_HEADING_RE.finditer(page.masked):
        heading = re.sub(r"[ \t]+#+[ \t]*$", "", match.group(2)).strip()
        headings.append(
            (
                match.start(),
                match.end(),
                len(match.group(1)),
                heading,
            )
        )

    findings: list[dict[str, Any]] = []
    for index, (_, content_start, level, heading) in enumerate(headings):
        content_end = len(page.masked)
        for following_start, _, following_level, _ in headings[index + 1 :]:
            if following_level <= level:
                content_end = following_start
                break
        # Code is hidden from the heading/link parser, but it is still real
        # section content.  Inspect the original slice and blank only nested
        # heading lines that were confirmed outside code by ``page.masked``.
        section_chars = list(page.text[content_start:content_end])
        for nested_start, nested_end, _, _ in headings[index + 1 :]:
            if nested_start >= content_end:
                break
            if nested_start < content_start:
                continue
            relative_start = nested_start - content_start
            relative_end = nested_end - content_start
            for position in range(
                relative_start, min(relative_end, len(section_chars))
            ):
                if section_chars[position] not in "\r\n":
                    section_chars[position] = " "
        section = "".join(section_chars)
        section = _HTML_COMMENT_RE.sub("", section)
        section = re.sub(
            r"^[ \t]*\^[A-Za-z0-9][A-Za-z0-9_-]*[ \t]*$",
            "",
            section,
            flags=re.MULTILINE,
        )
        if section.strip():
            continue
        line = page.masked.count("\n", 0, headings[index][0]) + 1
        findings.append({"path": page.path, "line": line, "heading": heading})
    return findings


def _orphan_candidate(page: _Page, wiki_prefix: str) -> bool:
    name = PurePosixPath(page.path).name.casefold()
    if name in _ORPHAN_EXCLUDED_NAMES:
        return False
    relative = (
        page.path if wiki_prefix == "." else page.path.removeprefix(f"{wiki_prefix}/")
    )
    folded = relative.casefold()
    if folded.startswith("meta/") or folded.startswith("folds/"):
        return False
    return True


def _ledger_contracts() -> tuple[str, str, Any, Any]:
    """Import provenance contracts in package and direct-script modes."""

    try:
        from .ledgers import (
            CLAIM_PATH,
            SOURCE_PATH,
            validate_claim_ledger,
            validate_source_ledger,
        )
    except ImportError:  # pragma: no cover - direct script compatibility
        package_root = str(Path(__file__).resolve().parents[1])
        if package_root not in sys.path:
            sys.path.insert(0, package_root)
        from claude_obsidian.ledgers import (
            CLAIM_PATH,
            SOURCE_PATH,
            validate_claim_ledger,
            validate_source_ledger,
        )
    return SOURCE_PATH, CLAIM_PATH, validate_source_ledger, validate_claim_ledger


def _transaction_reader() -> Any:
    """OKF fork: upstream's transaction core is not vendored. Plain read that
    still refuses to follow a symlinked path, which is the only property the
    lint pass depended on."""

    def read_vault_regular(root: Path, relative: str, limit: int = 0) -> bytes | None:
        target = Path(root) / relative
        if target.is_symlink() or not target.is_file():
            return None
        return target.read_bytes()

    return read_vault_regular


def _read_ledger(
    root: Path, relative: str
) -> tuple[Mapping[str, Any] | None, list[dict[str, str]]]:
    """Read one regular vault ledger without following symlinked components."""

    try:
        raw = _transaction_reader()(root, relative, limit=16 * 1024 * 1024)
        if raw is None:
            return None, []
        try:
            from .ledgers import strict_json_loads
        except ImportError:  # pragma: no cover - direct script compatibility
            from claude_obsidian.ledgers import strict_json_loads
        payload = strict_json_loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, [
            {
                "path": relative,
                "message": f"cannot read provenance ledger: {exc.__class__.__name__}",
            }
        ]
    if not isinstance(payload, Mapping):
        return None, [
            {"path": relative, "message": "provenance ledger must be a JSON object"}
        ]
    return payload, []


def _provenance_errors(root: Path, *, as_of: date) -> list[dict[str, str]]:
    """OKF fork: no-op. The source/claim ledgers were rejected for this vault;
    provenance stays instruction-level (references/research-discipline.md)."""

    return []


def _unused_provenance_errors(root: Path, *, as_of: date) -> list[dict[str, str]]:

    source_path, claim_path, validate_source, validate_claim = _ledger_contracts()
    source, errors = _read_ledger(root, source_path)
    claim, claim_read_errors = _read_ledger(root, claim_path)
    errors.extend(claim_read_errors)
    if source is None and claim is None:
        return sorted(errors, key=_entry_sort_key)
    if source is None:
        errors.append(
            {
                "path": source_path,
                "message": "source ledger is required when a claim ledger exists",
            }
        )
        return sorted(errors, key=_entry_sort_key)
    for finding in validate_source(source, vault_root=root, as_of=as_of):
        errors.append(
            {
                "path": source_path,
                "field": finding["path"],
                "message": finding["message"],
            }
        )
    if claim is not None:
        for finding in validate_claim(claim, source, as_of=as_of, vault_root=root):
            errors.append(
                {
                    "path": claim_path,
                    "field": finding["path"],
                    "message": finding["message"],
                }
            )
    return sorted(errors, key=_entry_sort_key)


# OKF v0.3 path fields, status vocabulary and upgrade readiness (#100 b).
STATUS_VOCABULARY = ("draft", "stable", "deprecated")
UPGRADE_TARGET = "0.3"
# Top-level frontmatter keys that make a page worth a YAML parse in lint.
_OKF_LINT_KEYS = frozenset(
    {"resource", "sources", "superseded_by", "computation", "executor", "attester", "status"}
)
# Warnings: reported and counted per category, never part of ``issues_found``.
_WARNING_CATEGORIES = frozenset({"fallback_only_paths", "status_out_of_vocabulary"})
# Keys OKF v0.3 defines at the top level; any other non-`x-` key is an
# unprefixed extension key (§4.1).
_OKF_KEYS = frozenset(
    {
        "type", "title", "description", "resource", "tags", "sources",
        "usage_window", "generated", "verified", "status", "superseded_by",
        "stale_after", "runtime", "parameters", "computation", "executor",
        "attester",
    }
)
_WHITESPACE_RE = re.compile(r"\s")
_STATUS_SAMPLE_PATHS = 10
_VALIDATOR: Any = None


def _validator() -> Any:
    """Load the sibling ``validate.py`` once; its frontmatter parser and
    timestamp rules are the single implementation lint and doctor share."""

    global _VALIDATOR
    if _VALIDATOR is None:
        directory = Path(__file__).resolve().parent
        spec = importlib.util.spec_from_file_location(
            "okf_mw_lint_validate", directory / "validate.py"
        )
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"cannot load validate.py from {directory}")
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(directory))  # validate.py imports okf_paths by bare name
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(directory))
        _VALIDATOR = module
    return _VALIDATOR


def _declared_version(wiki_dir: Path) -> str | None:
    """The `okf_version` the bundle declares in its root index.md, if any."""

    return cast(
        "str | None", _validator()._bundle_version(wiki_dir / "index.md", wiki_dir)
    )


# The pieces scripts/okf_upgrade.py shares with this module, so the readiness
# scan and the migration use one implementation.
OKF_KEYS = _OKF_KEYS
validator_module = _validator


def _path_fields(data: Mapping[str, Any]) -> list[tuple[str, str, bool]]:
    """``(field, value, may_be_descriptor)`` for each path field (OKF §6.2).

    Only ``resource`` and ``sources[].resource`` can hold a scope descriptor
    (§5.1); the other fields are always a path or a URI.
    """

    found: list[tuple[str, str, bool]] = []

    def add(field: str, value: Any, descriptor: bool = False) -> None:
        if isinstance(value, str) and value.strip():
            found.append((field, value.strip(), descriptor))

    add("resource", data.get("resource"))
    add("superseded_by", data.get("superseded_by"))
    add("computation", data.get("computation"))
    for key in ("executor", "attester"):
        block = data.get(key)
        if isinstance(block, Mapping):
            add(f"{key}.resource", block.get("resource"))
    sources = data.get("sources")
    if isinstance(sources, list):
        for index, entry in enumerate(sources):
            if isinstance(entry, Mapping):
                add(f"sources[{index}].resource", entry.get("resource"), True)
    return found


def _resolve_path_field(
    value: str,
    may_describe: bool,
    source_rel: str,
    known: Mapping[str, str],
    directories: Collection[str],
    prefix: str,
    fallback: bool,
) -> tuple[str, str | None]:
    """Resolve one path-field value by OKF §6; return ``(outcome, path)``.

    ``source_rel`` is the page's path inside the bundle, ``known`` maps the
    casefolded path of every file to its path, ``directories`` holds the
    casefolded directories (a link to one is valid, §6.1) and ``prefix`` is
    where the bundle root sits in those paths (``"."`` when they are
    bundle-relative). Outcomes: ``skip`` (a URI, a dot-path outside the bundle
    or a path that leaves the bundle), ``edge`` (resolves by the v0.3 rule; the
    path is ``None`` for a directory), ``fallback`` (resolves only from the
    bundle root, §12.1, when ``fallback``), ``descriptor`` (resolves nowhere
    and ``may_describe``: a scope descriptor, §5.1, which is not a path),
    ``broken``. Resolution comes first, so a real path that contains a space
    is never mistaken for a descriptor.
    """

    if _URI_SCHEME_RE.match(value) or value.startswith("//"):
        return "skip", None
    target = urllib.parse.unquote(value.split("#", 1)[0]).replace("\\", "/")
    if not target:
        return "skip", None
    # Dot-paths (`.raw/agent-captures/<hash>`) are not part of the bundle (§3.2).
    if any(part.startswith(".") and part not in {".", ".."} for part in target.split("/")):
        return "skip", None
    is_directory_link = target.endswith("/")
    if is_directory_link:
        target += "index.md"
    rooted = target.startswith("/")
    relative = posixpath.normpath(
        target.lstrip("/")
        if rooted
        else posixpath.join(posixpath.dirname(source_rel), target)
    )
    if relative == ".." or relative.startswith("../"):
        return "skip", None  # outside the bundle root: external (§6)

    def key(path: str) -> str:
        if path == ".":
            return path_identity(prefix)
        return path_identity(path if prefix == "." else f"{prefix}/{path}")

    def resolves(path: str) -> tuple[bool, str | None]:
        hit = known.get(key(path))
        if hit is not None:
            return True, hit
        directory = posixpath.dirname(path) if is_directory_link else path
        return key(directory or ".") in directories, None

    found, hit = resolves(relative)
    if found:
        return "edge", hit
    if fallback and not rooted:
        from_root = posixpath.normpath(target)
        if from_root != relative and not (from_root == ".." or from_root.startswith("../")):
            found, hit = resolves(from_root)
            if found:
                return "fallback", hit
    if may_describe and (
        _WHITESPACE_RE.search(value)
        or ("/" not in target and not PurePosixPath(target).suffix)
    ):
        return "descriptor", None
    return "broken", None


def _directory_keys(files: Iterable[str], prefix: str) -> set[str]:
    """Casefolded directories (every ancestor, and the bundle root ``prefix``)
    of the casefolded file keys in ``files``."""

    found = {path_identity(prefix)}
    for path in files:
        parent = posixpath.dirname(path)
        while parent and parent not in found:
            found.add(parent)
            parent = posixpath.dirname(parent)
    return found


def _status_outside_vocabulary(data: Mapping[str, Any]) -> str | None:
    """The raw ``status`` when it is not `draft | stable | deprecated` (§5.4)."""

    status = data.get("status")
    if isinstance(status, str) and status.strip() and status not in STATUS_VOCABULARY:
        return status
    return None


status_outside_vocabulary = _status_outside_vocabulary
declared_version = _declared_version


def _frontmatter_line(page: _Page, value: str, *, key: str | None = None) -> int:
    """First frontmatter line holding ``value``, or starting with ``key:``."""

    head = page.text[: page.frontmatter.end_offset].split("\n")
    return next(
        (
            number
            for number, line in enumerate(head, 1)
            if (re.match(rf"{re.escape(key)}\s*:", line) if key else value in line)
        ),
        1,
    )


def _rejected_by_v03(container: Mapping[str, Any], key: str) -> bool:
    """A timestamp v0.2 accepts (offset optional) but the v0.3 rule rejects."""

    validator = _validator()
    if validator._blank(container.get(key)):
        return False
    errors: list[dict[str, str]] = []
    validator._validate_date_like(errors, container, key, strict=True)  # type: ignore[arg-type]
    if not errors:
        return False
    lenient: list[dict[str, str]] = []
    validator._validate_date_like(lenient, container, key)  # type: ignore[arg-type]
    return not lenient


# The words for each readiness count. Doctor, the ``okf-upgrade`` report and its
# plan all print these, so a category is worded in one place.
UPGRADE_BLOCKING_LABELS = {
    "statusOutOfVocabulary": "status outside draft/stable/deprecated",
    "legacySources": "legacy string sources",
    "sourcesWithoutResource": "sources without resource",
    "naiveTimestamps": "timestamps without an offset",
    "verifiedMissingByAt": "verified entries missing by/at",
    "fallbackOnlyPaths": "fallback-only paths",
}
UPGRADE_INFORMATIONAL_LABELS = {
    "unprefixedExtensionKeys": "unprefixed extension keys",
    "nonConceptMarkdown": "non-concept .md files",
    "unresolvedPaths": "unresolved path fields",
}


def _dotted(path: Sequence[Any]) -> str:
    """``("sources", 0, "last_modified")`` as ``sources[0].last_modified``."""

    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else f".{part}" if text else str(part)
    return text


def naive_timestamp_paths(data: Mapping[str, Any]) -> list[tuple[Any, ...]]:
    """Key/index paths into ``data`` of timestamps v0.2 accepts and v0.3 rejects.

    The single list of v0.3 timestamp keys (§5): ``generated.at``,
    ``verified[].at``, ``stale_after``, ``sources[].last_modified`` and the
    ``usage_window`` ``from``/``to`` of the page and of each source.
    """

    found: list[tuple[Any, ...]] = []

    def naive(container: Any, path: tuple[Any, ...], *keys: str) -> None:
        if isinstance(container, Mapping):
            found.extend(path + (key,) for key in keys if _rejected_by_v03(container, key))

    sources = data.get("sources")
    if isinstance(sources, list):
        for index, entry in enumerate(sources):
            if isinstance(entry, Mapping):
                naive(entry, ("sources", index), "last_modified")
                naive(entry.get("usage_window"), ("sources", index, "usage_window"), "from", "to")
    verified = data.get("verified")
    if isinstance(verified, list):
        for index, entry in enumerate(verified):
            naive(entry, ("verified", index), "at")
    elif not _validator()._blank(verified):
        naive(verified, ("verified",), "at")
    naive(data.get("generated"), ("generated",), "at")
    naive(data, (), "stale_after")
    naive(data.get("usage_window"), ("usage_window",), "from", "to")
    return found


def _provenance_findings(data: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """One concept's provenance and timestamp findings as ``(count key, detail)``."""

    blank = _validator()._blank
    found: list[tuple[str, dict[str, Any]]] = []
    sources = data.get("sources")
    if isinstance(sources, str):
        found.append(("legacySources", {"index": None, "entry": sources}))
    elif isinstance(sources, list):
        for index, entry in enumerate(sources):
            if isinstance(entry, str):
                found.append(("legacySources", {"index": index, "entry": entry}))
            elif isinstance(entry, Mapping) and blank(entry.get("resource")):
                found.append(("sourcesWithoutResource", {"index": index}))
    verified = data.get("verified")
    entries = [] if blank(verified) else verified if isinstance(verified, list) else [verified]
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or blank(entry.get("by")) or blank(entry.get("at")):
            found.append(("verifiedMissingByAt", {"index": index if isinstance(verified, list) else None}))
    found.extend(("naiveTimestamps", {"field": _dotted(path)}) for path in naive_timestamp_paths(data))
    return found


class BundlePaths:
    """OKF §6 path-field resolution against the files of one bundle.

    ``relatives`` are the bundle-relative paths of its files. ``resolve`` is
    ``_resolve_path_field`` with the bundle-relative tables built once; the
    readiness scan and ``okf-upgrade`` share it.
    """

    def __init__(self, relatives: Iterable[str]) -> None:
        self.known = {path_identity(relative): relative for relative in relatives}
        self.directories = _directory_keys(self.known, ".")

    def resolve(
        self, value: str, may_describe: bool, source_rel: str, fallback: bool
    ) -> tuple[str, str | None]:
        return _resolve_path_field(
            value, may_describe, source_rel, self.known, self.directories, ".", fallback
        )


def okf_upgrade_pages(root: str | os.PathLike[str]) -> tuple[Path, list[tuple[Path, str]]]:
    """``(wiki directory, [(path, bundle-relative path), ...])`` of every file
    in the bundle under ``root`` (the vault or its ``wiki`` directory), in the
    order the readiness scan walks them. Raises ``ValueError`` without a wiki."""

    wiki_dir, _ = _wiki_location(Path(root).expanduser().resolve())
    if not wiki_dir.is_dir() or wiki_dir.is_symlink():
        raise ValueError(f"no wiki directory under {root}")
    return wiki_dir, [(path, path.relative_to(wiki_dir).as_posix()) for path in _walk_files(wiki_dir)]


def is_upgrade_candidate(relative: str) -> bool:
    """Whether a bundle file is a page the readiness scan and okf-upgrade read."""

    name = posixpath.basename(relative).casefold()
    return name.endswith(".md") and name not in _OKF_GENERATED_NAMES


def okf_upgrade_readiness(
    root: str | os.PathLike[str],
    *,
    deadline: float = 10.0,
    texts: Mapping[str, str] | None = None,
    findings: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Count what blocks declaring OKF v0.3 in the bundle under ``root``.

    Read-only and in-process (no subprocess per page). ``root`` is the vault
    or the ``wiki`` directory itself. Scanning stops after ``deadline`` seconds
    and reports ``complete: false``. ``ready`` means a complete scan with no
    blocking count; ``informational`` counts never block. Raises ``ValueError``
    when there is no wiki directory or PyYAML is missing.

    ``texts`` maps bundle-relative paths to the text to scan instead of the
    file (what ``okf-upgrade`` would write). A dict passed as ``findings`` is
    filled with one ``{"path", ...}`` entry per counted finding, by count key.
    """

    wiki_dir, entries = okf_upgrade_pages(root)
    validator = _validator()
    if validator.yaml is None:
        raise ValueError("PyYAML is required to read frontmatter")
    declared = _declared_version(wiki_dir)
    fallback = declared != UPGRADE_TARGET
    paths = BundlePaths(relative for _, relative in entries)
    counts = dict.fromkeys(UPGRADE_BLOCKING_LABELS, 0)
    informational = dict.fromkeys(UPGRADE_INFORMATIONAL_LABELS, 0)
    scanned = 0
    complete = True
    started = time.monotonic()

    def found(category: str, relative: str, detail: Mapping[str, Any]) -> None:
        counts_or_info = counts if category in counts else informational
        counts_or_info[category] += len(detail["keys"]) if category == "unprefixedExtensionKeys" else 1
        if findings is not None:
            findings.setdefault(category, []).append({"path": relative, **detail})

    for path, relative in entries:
        if not is_upgrade_candidate(relative):
            continue
        if time.monotonic() - started > deadline:
            complete = False
            break
        try:
            text = texts[relative] if texts and relative in texts else path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        scanned += 1
        if not validator._has_frontmatter_delimiters(text):
            found("nonConceptMarkdown", relative, {})
            continue
        data, error = validator._parse_frontmatter_yaml(text)
        if error is not None or not isinstance(data, dict):
            continue  # validate.py already reports it, under every version
        page_type = data.get("type")
        if page_type is None or (isinstance(page_type, str) and not page_type.strip()):
            found("nonConceptMarkdown", relative, {})
            continue
        status = _status_outside_vocabulary(data)
        if status is not None:
            found("statusOutOfVocabulary", relative, {"status": status})
        for field, value, may_describe in _path_fields(data):
            outcome, _ = paths.resolve(value, may_describe, relative, fallback)
            if outcome == "fallback":
                found("fallbackOnlyPaths", relative, {"field": field, "value": value})
            elif outcome == "broken":
                found("unresolvedPaths", relative, {"field": field, "value": value})
        for category, detail in _provenance_findings(data):
            found(category, relative, detail)
        keys = [
            key
            for key in data
            if isinstance(key, str) and key not in _OKF_KEYS and not key.startswith("x-")
        ]
        if keys:
            found("unprefixedExtensionKeys", relative, {"keys": keys})
    return {
        "declared": declared,
        "target": UPGRADE_TARGET,
        "ready": complete and not any(counts.values()),
        "complete": complete,
        "reason": None if complete else "scan-deadline",
        "pagesScanned": scanned,
        "counts": counts,
        "informational": informational,
    }


def _group_by_status(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Markdown-only view of ``status_out_of_vocabulary``: one group per value,
    most frequent first, with a sample of its pages (the JSON keeps every page)."""

    pages: dict[str, list[str]] = {}
    for entry in entries:
        pages.setdefault(entry["status"], []).append(entry["source"])
    return [
        {
            "status": status,
            "count": len(paths),
            "paths": sorted(paths, key=_path_sort_key)[:_STATUS_SAMPLE_PATHS],
        }
        for status, paths in sorted(pages.items(), key=lambda item: (-len(item[1]), item[0]))
    ]


def _safe_report_text(value: str) -> str:
    output: list[str] = []
    for character in value:
        codepoint = ord(character)
        if character == "\\":
            output.append("\\\\")
        elif codepoint < 0x20 or codepoint == 0x7F or 0xD800 <= codepoint <= 0xDFFF:
            output.append(f"\\u{codepoint:04x}")
        else:
            output.append(character)
    return "".join(output)


def _sanitize_report_value(value: Any) -> Any:
    if isinstance(value, str):
        return _safe_report_text(value)
    if isinstance(value, list):
        return [_sanitize_report_value(item) for item in value]
    if isinstance(value, dict):
        return {
            _safe_report_text(key)
            if isinstance(key, str)
            else key: _sanitize_report_value(item)
            for key, item in value.items()
        }
    return value


def _hidden_text(text: str) -> bool:
    """Whether the page's retrieval policy keeps it out of lists (`no-search`, `withdrawn` or unusable)."""
    return _validator().retrieval_policy(text) not in (None, "no-recall")


def _without_hidden(entries: list[dict[str, Any]], hidden: set[str]) -> list[dict[str, Any]]:
    """Drop findings about a hidden page or resolved to one, and hidden names inside the others."""
    kept = []
    for entry in entries:
        if any(isinstance(value, str) and value in hidden for value in entry.values()):
            continue
        entry = {key: [item for item in value if not (isinstance(item, str) and item in hidden)]
                 if isinstance(value, list) else value for key, value in entry.items()}
        if "basename" in entry and len(entry["paths"]) < 2:
            continue
        kept.append(entry)
    return kept


def lint_vault(
    root: str | os.PathLike[str], *, as_of: date | str | None = None
) -> dict[str, Any]:
    """Return a deterministic, JSON-serializable lint report.

    ``root`` is normally the vault directory containing ``wiki/``.  Passing a
    directory named ``wiki`` is also supported.  Symlinked files and symlinked
    directories are not followed.  The function performs no filesystem writes.
    """

    root_path = Path(root).expanduser()
    if not root_path.is_dir():
        raise ValueError(f"vault root is not a directory: {root_path}")
    root_path = root_path.resolve()
    wiki_dir, wiki_prefix = _wiki_location(root_path)
    vault_root = root_path.parent if wiki_prefix == "." else root_path
    if as_of is None:
        audit_date = datetime.now(timezone.utc).date()
    elif isinstance(as_of, datetime):
        raise ValueError("as_of must be an ISO date, date object, or null")
    elif isinstance(as_of, date):
        audit_date = as_of
    elif isinstance(as_of, str):
        try:
            audit_date = date.fromisoformat(as_of)
        except ValueError as exc:
            raise ValueError("as_of must be an ISO YYYY-MM-DD date") from exc
    else:
        raise ValueError("as_of must be an ISO date, date object, or null")
    patterns, configuration_errors = _load_allowlist(vault_root)

    all_paths = _walk_files(root_path)
    pages_by_path: dict[str, _Page] = {}
    targets: list[_Target] = []
    hidden: set[str] = set()  # pages kept out of lists by their retrieval policy
    read_errors: list[dict[str, str]] = []
    for path in all_paths:
        relative = path.relative_to(root_path).as_posix()
        page: _Page | None = None
        if path.suffix.casefold() == ".md":
            try:
                page = _page_metadata(path, relative, wiki_prefix)
                pages_by_path[relative] = page
            except (OSError, UnicodeError) as exc:
                if isinstance(exc, UnicodeError) and _hidden_text(path.read_bytes().decode("utf-8", "replace")):
                    hidden.add(relative)
                read_errors.append(
                    {
                        "path": relative,
                        "message": f"unable to read Markdown: {exc.__class__.__name__}",
                    }
                )
        targets.append(_Target(path=relative, absolute=path, page=page))

    if wiki_prefix == ".":
        wiki_pages = sorted(
            pages_by_path.values(), key=lambda page: _path_sort_key(page.path)
        )
    elif wiki_dir.is_dir():
        wiki_pages = sorted(
            (page for page in pages_by_path.values() if page.is_wiki_page),
            key=lambda page: _path_sort_key(page.path),
        )
    else:
        wiki_pages = []

    resolver = _Resolver(targets, wiki_prefix)
    incoming: dict[str, set[str]] = {page.path: set() for page in wiki_pages}
    dead_links: list[dict[str, Any]] = []
    ambiguous_targets: list[dict[str, Any]] = []
    allowlisted: list[dict[str, Any]] = []
    stale_index_entries: list[dict[str, Any]] = []
    fallback_only_paths: list[dict[str, Any]] = []
    status_out_of_vocabulary: list[dict[str, Any]] = []
    links_scanned = 0
    # OKF §6: path fields resolve inside the bundle, so only wiki files matter.
    bundle_files = {path_identity(target.path): target.path for target in targets}
    bundle_directories = _directory_keys(bundle_files, wiki_prefix)
    bundle_prefix = "" if wiki_prefix == "." else f"{wiki_prefix}/"
    bundle_version = _declared_version(wiki_dir) if wiki_dir.is_dir() else None

    for page in wiki_pages:
        is_index = PurePosixPath(page.path).name.casefold() in {"index.md", "_index.md"}
        if (
            page.frontmatter.fields & _OKF_LINT_KEYS
            and PurePosixPath(page.path).name.casefold() not in _OKF_GENERATED_NAMES
        ):
            data, _ = _validator()._parse_frontmatter_yaml(page.text)
            if isinstance(data, dict):
                status = _status_outside_vocabulary(data)
                if status is not None:
                    status_out_of_vocabulary.append(
                        {
                            "source": page.path,
                            "line": _frontmatter_line(page, status, key="status"),
                            "status": status,
                        }
                    )
                for field, value, may_describe in _path_fields(data):
                    outcome, hit = _resolve_path_field(
                        value,
                        may_describe,
                        page.path.removeprefix(bundle_prefix),
                        bundle_files,
                        bundle_directories,
                        wiki_prefix,
                        bundle_version != UPGRADE_TARGET,
                    )
                    if outcome in {"skip", "descriptor"} or (
                        outcome == "broken" and bundle_version != UPGRADE_TARGET
                    ):
                        continue
                    line = _frontmatter_line(page, value)
                    links_scanned += 1
                    if hit is not None:
                        if hit in incoming and hit != page.path:
                            incoming[hit].add(page.path)
                    if outcome == "fallback":
                        fallback_only_paths.append(
                            {
                                "source": page.path,
                                "line": line,
                                "field": field,
                                "target": value,
                                "resolved_path": hit,
                            }
                        )
                    elif outcome == "broken":
                        link = _Link(page.path, line, value, value, None, None, "path-field", True)
                        entry = {
                            "source": page.path,
                            "line": line,
                            "field": field,
                            "target": value,
                            "syntax": "path-field",
                            "reason": "target-not-found",
                        }
                        if _is_allowlisted(link, patterns):
                            allowlisted.append({k: entry[k] for k in ("source", "line", "target", "reason")})
                        else:
                            dead_links.append(entry)
        for link in _parse_links(page):
            links_scanned += 1
            candidates = resolver.resolve(link)
            if len(candidates) > 1:
                entry = {
                    "source": link.source,
                    "line": link.line,
                    "target": link.target,
                    "syntax": link.syntax,
                    "candidates": [candidate.path for candidate in candidates],
                }
                ambiguous_targets.append(entry)
                if is_index:
                    stale_index_entries.append({**entry, "reason": "ambiguous-target"})
                continue

            if not candidates:
                reason = "target-not-found"
                if _is_allowlisted(link, patterns):
                    allowlisted.append(
                        {
                            "source": link.source,
                            "line": link.line,
                            "target": link.target,
                            "reason": reason,
                        }
                    )
                    continue
                entry = {
                    "source": link.source,
                    "line": link.line,
                    "target": link.target,
                    "syntax": link.syntax,
                    "reason": reason,
                }
                dead_links.append(entry)
                if is_index:
                    stale_index_entries.append(entry.copy())
                continue

            candidate = candidates[0]
            if candidate.path in incoming and candidate.path != link.source:
                incoming[candidate.path].add(link.source)
            fragment_reason = _fragment_error(link, candidate)
            if fragment_reason is None:
                continue
            if _is_allowlisted(link, patterns):
                allowlisted.append(
                    {
                        "source": link.source,
                        "line": link.line,
                        "target": link.target,
                        "reason": fragment_reason,
                    }
                )
                continue
            entry = {
                "source": link.source,
                "line": link.line,
                "target": link.target,
                "syntax": link.syntax,
                "reason": fragment_reason,
                "resolved_path": candidate.path,
            }
            dead_links.append(entry)
            if is_index:
                stale_index_entries.append(entry.copy())

    duplicate_basenames: list[dict[str, Any]] = []
    basename_groups: dict[str, list[_Page]] = {}
    for page in wiki_pages:
        basename_groups.setdefault(path_identity(PurePosixPath(page.path).stem), []).append(
            page
        )
    for group in basename_groups.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda page: _path_sort_key(page.path))
        # Directory-local `_index.md` files are an intentional Obsidian
        # convention. An unsafe unqualified `[[_index]]` still appears in
        # `ambiguous_targets`; path-qualified links remain noise-free.
        if PurePosixPath(ordered[0].path).stem.casefold() == "_index":
            continue
        # OKF fork: every directory legitimately holds its own generated
        # index.md; that is the layout sync.py produces, not a collision.
        if f"{PurePosixPath(ordered[0].path).stem.casefold()}.md" in _OKF_GENERATED_NAMES:
            continue
        duplicate_basenames.append(
            {
                "basename": PurePosixPath(ordered[0].path).stem,
                "paths": [page.path for page in ordered],
            }
        )

    orphans = [
        {"path": page.path}
        for page in wiki_pages
        if _orphan_candidate(page, wiki_prefix) and not incoming.get(page.path)
    ]
    missing_frontmatter = []
    empty_sections: list[dict[str, Any]] = []
    for page in wiki_pages:
        # OKF fork: generated files are exempt from page rules, exactly as
        # validate.py exempts them by name.
        if PurePosixPath(page.path).name.casefold() in _OKF_GENERATED_NAMES:
            continue
        missing = [
            field
            for field in REQUIRED_FRONTMATTER_FIELDS
            if field not in page.frontmatter.fields
        ]
        if missing:
            missing_frontmatter.append(
                {
                    "path": page.path,
                    "has_frontmatter": page.frontmatter.present,
                    "missing_fields": missing,
                }
            )
        empty_sections.extend(_empty_sections(page))

    dead_links.sort(key=_entry_sort_key)
    ambiguous_targets.sort(key=_entry_sort_key)
    allowlisted.sort(key=_entry_sort_key)
    stale_index_entries.sort(key=_entry_sort_key)
    duplicate_basenames.sort(key=_entry_sort_key)
    orphans.sort(key=_entry_sort_key)
    missing_frontmatter.sort(key=_entry_sort_key)
    empty_sections.sort(key=_entry_sort_key)
    fallback_only_paths.sort(key=_entry_sort_key)
    status_out_of_vocabulary.sort(key=_entry_sort_key)
    read_errors.sort(key=_entry_sort_key)
    configuration_errors.sort(key=_entry_sort_key)
    provenance_errors = _provenance_errors(vault_root, as_of=audit_date)

    categories: dict[str, list[dict[str, Any]]] = {
        "dead_links": dead_links,
        "ambiguous_targets": ambiguous_targets,
        "duplicate_basenames": duplicate_basenames,
        "orphans": orphans,
        "missing_frontmatter": missing_frontmatter,
        "empty_sections": empty_sections,
        "stale_index_entries": stale_index_entries,
        "read_errors": read_errors,
        "configuration_errors": configuration_errors,
        "provenance_errors": provenance_errors,
        "fallback_only_paths": fallback_only_paths,
        "status_out_of_vocabulary": status_out_of_vocabulary,
    }
    hidden.update(page.path for page in wiki_pages if _hidden_text(page.text))
    if hidden:
        categories = {name: _without_hidden(entries, hidden) for name, entries in categories.items()}
        allowlisted = _without_hidden(allowlisted, hidden)
    category_counts = {name: len(entries) for name, entries in categories.items()}
    issues_found = sum(
        count for name, count in category_counts.items() if name not in _WARNING_CATEGORIES
    )

    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "engine_version": ENGINE_VERSION,
        "as_of": audit_date.isoformat(),
        "summary": {
            "pages_scanned": len(wiki_pages),
            "links_scanned": links_scanned,
            "issues_found": issues_found,
            "warnings_found": sum(
                count for name, count in category_counts.items() if name in _WARNING_CATEGORIES
            ),
            "allowlisted_dangling_links": len(allowlisted),
            "category_counts": category_counts,
        },
        **categories,
        "allowlisted_dangling_links": allowlisted,
    }
    return cast(dict[str, Any], _sanitize_report_value(report))


def _code(value: Any) -> str:
    text = str(value).replace("\n", " ")
    run = 1
    while "`" * run in text:
        run += 1
    fence = "`" * run
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def _none_or_items(
    lines: list[str], entries: Sequence[dict[str, Any]], render: Any
) -> None:
    if not entries:
        lines.append("None.")
        return
    lines.extend(render(entry) for entry in entries)


def render_markdown(report: dict[str, Any]) -> str:
    """Render a version 1 lint report as deterministic Markdown."""

    if report.get("version") != REPORT_VERSION:
        raise ValueError(f"unsupported lint report version: {report.get('version')!r}")
    summary = report.get("summary", {})
    lines = [
        "# Wiki Lint Report",
        "",
        f"Report schema: {_code(report['version'])}. Engine: {_code(report.get('engine_version', 'unknown'))}.",
        f"Provenance freshness as of: {_code(report.get('as_of', 'unknown'))}.",
        "",
        "## Summary",
        "",
        f"- Pages scanned: {summary.get('pages_scanned', 0)}",
        f"- Links scanned: {summary.get('links_scanned', 0)}",
        f"- Issues found: {summary.get('issues_found', 0)}",
        f"- Warnings found: {summary.get('warnings_found', 0)}",
        f"- Allowlisted dangling links: {summary.get('allowlisted_dangling_links', 0)}",
    ]

    sections: list[tuple[str, str, Any]] = [
        (
            "Dead Links",
            "dead_links",
            lambda item: (
                f"- {_code(item['source'])}:{item['line']} -> {_code(item['target'])} "
                f"({item['reason']})"
            ),
        ),
        (
            "Ambiguous Targets",
            "ambiguous_targets",
            lambda item: (
                f"- {_code(item['source'])}:{item['line']} -> {_code(item['target'])}; "
                f"candidates: {', '.join(_code(path) for path in item['candidates'])}"
            ),
        ),
        (
            "Duplicate Basenames",
            "duplicate_basenames",
            lambda item: (
                f"- {_code(item['basename'])}: "
                f"{', '.join(_code(path) for path in item['paths'])}"
            ),
        ),
        (
            "Orphan Pages",
            "orphans",
            lambda item: f"- {_code(item['path'])}: no inbound links",
        ),
        (
            "Frontmatter Gaps",
            "missing_frontmatter",
            lambda item: (
                f"- {_code(item['path'])}: missing "
                f"{', '.join(_code(field) for field in item['missing_fields'])}"
            ),
        ),
        (
            "Empty Sections",
            "empty_sections",
            lambda item: (
                f"- {_code(item['path'])}:{item['line']}: {_code(item['heading'])}"
            ),
        ),
        (
            "Stale Index Entries",
            "stale_index_entries",
            lambda item: (
                f"- {_code(item['source'])}:{item['line']} -> {_code(item['target'])} "
                f"({item['reason']})"
            ),
        ),
        (
            "Fallback-only Path Fields",
            "fallback_only_paths",
            lambda item: (
                f"- {_code(item['source'])}:{item['line']} {_code(item['field'])} -> "
                f"{_code(item['target'])} resolves only from the bundle root "
                f"({_code(item['resolved_path'])}; OKF §12.1)"
            ),
        ),
        (
            "Status Outside Vocabulary",
            "status_out_of_vocabulary",
            lambda item: (
                f"- {_code(item['status'])}: {item['count']} page(s); "
                f"{', '.join(_code(path) for path in item['paths'])}"
            ),
        ),
        (
            "Read Errors",
            "read_errors",
            lambda item: f"- {_code(item['path'])}: {item['message']}",
        ),
        (
            "Configuration Errors",
            "configuration_errors",
            lambda item: f"- {_code(item['path'])}: {item['message']}",
        ),
        (
            "Provenance Errors",
            "provenance_errors",
            lambda item: (
                f"- {_code(item['path'])}"
                f"{':' + _code(item['field']) if item.get('field') else ''}: "
                f"{item['message']}"
            ),
        ),
        (
            "Allowlisted Dangling Links",
            "allowlisted_dangling_links",
            lambda item: (
                f"- {_code(item['source'])}:{item['line']} -> {_code(item['target'])} "
                f"({item['reason']})"
            ),
        ),
    ]
    for title, key, renderer in sections:
        lines.extend(["", f"## {title}", ""])
        entries = report.get(key, [])
        if not isinstance(entries, list):
            raise ValueError(f"report field {key!r} must be a list")
        if key == "status_out_of_vocabulary":
            entries = _group_by_status(entries)
        _none_or_items(lines, entries, renderer)
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lint an Obsidian wiki without modifying it"
    )
    parser.add_argument(
        "root", nargs="?", default=".", help="vault root (default: current directory)"
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="stdout format",
    )
    parser.add_argument(
        "--as-of",
        help="ISO YYYY-MM-DD provenance freshness date (default: current UTC date)",
    )
    args = parser.parse_args(argv)
    try:
        report = lint_vault(args.root, as_of=args.as_of)
    except (OSError, ValueError) as exc:
        print(f"lint error: {exc}", file=sys.stderr)
        return 2
    if args.format == "markdown":
        sys.stdout.write(render_markdown(report))
    else:
        json.dump(report, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
