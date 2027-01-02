#!/usr/bin/env python3
"""
OKF frontmatter validation for wiki markdown files.

Validates that a .md file conforms to the Open Knowledge Format (OKF)
frontmatter specification. Only `type` is required. Legacy v0.1 shapes
(last_updated, updated, source_url, scalar/string-list sources) and v0.2
values are accepted so an existing vault keeps validating under dual-read.

The OKF v0.3 rules that are stricter than v0.2 (timestamps need an offset or
are date-only, `sources[].resource` and `verified` `by`/`at` are required)
apply only when the bundle declares `okf_version: "0.3"` in its root
`wiki/index.md`. The bundle version is read from `--wiki`; without it, from the
outermost enclosing `wiki/` directory that holds a root `index.md`. A nested
folder that is itself named `wiki` never becomes the bundle root. Callers that
know the vault pass `--wiki <vault>/wiki`.

Usage:
    validate.py <path-to-.md-file> [--wiki <wiki-dir>] [--existing]

For existing Markdown files, `--existing` warns when YAML frontmatter or its
`type` field is missing (OKF §3.2). The write path rejects such pages.

Exit codes:
    0: valid OKF frontmatter (warnings may be present)
    1: invalid (result printed to stderr as JSON)
    2: not a markdown file or bad usage
"""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

from okf_paths import APPEND_ONLY_WIKI_FILES, RESERVED_WIKI_FILES, in_set

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


if yaml is not None:
    class _UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            self.flatten_mapping(node)
            seen = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    duplicate = key in seen
                    seen.add(key)
                except TypeError:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping", node.start_mark,
                        "unhashable key", key_node.start_mark)
                if duplicate:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping", node.start_mark,
                        "duplicate key", key_node.start_mark)
            return super().construct_mapping(node, deep=deep)


def _is_root_level_index(file_path: Path, strict_wiki_dir: Path | None = None) -> bool:
    """Determine if an index.md is at vault root level.

    Under a v0.3 bundle (`strict_wiki_dir` is its root) a page inside the
    bundle is root-level only when its parent is the bundle root, so an
    `index.md` in a nested folder named `wiki` is a subdirectory index.

    The canonical root index is <vault>/wiki/index.md — the one sync.py writes
    'okf_version' into (sync.py: is_root = dirpath == ''). Its parent is the
    wiki/ directory itself, which contains neither marker below, so matching on
    the parent's name is what keeps this in agreement with the generator.
    Vault-root markers are kept as a fallback for a <vault>/index.md layout.
    """
    parent = file_path.resolve().parent
    if strict_wiki_dir is not None:
        root = strict_wiki_dir.resolve()
        if parent == root:
            return True
        if root in parent.parents:
            return False
    if parent.name.casefold() == "wiki":
        return True
    if (parent / "wiki").is_dir():
        return True
    if (parent / ".obsidian").is_dir():
        return True
    return False


_SUPPORTED_VERSIONS = ("0.1", "0.2", "0.3")
_INVALID_VERSION = "okf_version must be '0.3', '0.2' (or legacy '0.1') if present"
_STRICT_VERSION = "0.3"


def _has_root_index(directory: Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            # Presence selects this bundle even if the reserved entry is invalid.
            return any(entry.name.casefold() == "index.md" for entry in entries)
    except OSError:
        return False


def _find_wiki_dir(file_path: Path) -> Path | None:
    """The outermost enclosing `wiki` directory with a root index.md, or None.

    A nested folder named `wiki` inside a bundle is a subdirectory, not the
    bundle root, so the outermost candidate wins. None (e.g. a temp draft)
    keeps the lenient v0.2 rules.
    """
    # Resolve directory aliases but do not follow the file being validated.
    for parent in reversed((file_path.parent.resolve() / file_path.name).parents):
        if parent.name.casefold() == "wiki" and _has_root_index(parent):
            return parent
    return None


def _bundle_version_info(file_path: Path, wiki_dir: Path | None = None) -> tuple[str | None, str | None]:
    """Return the declaration and any root error; an absent declaration is legacy."""
    wiki_dir = wiki_dir or _find_wiki_dir(file_path)
    if wiki_dir is None:
        return None, None
    try:
        # Pin the directory and open the selected regular file without following
        # a replacement symlink or blocking on a replacement FIFO.
        dir_fd = os.open(wiki_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            directory = os.fstat(dir_fd)
            with os.scandir(dir_fd) as entries:
                for entry in entries:
                    if entry.name.casefold() == "index.md":
                        name = entry.name
                        before = entry.stat(follow_symlinks=False)
                        if not stat.S_ISREG(before.st_mode):
                            raise OSError("root index is not a regular file")
                        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                                     getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
                        try:
                            opened = os.fstat(fd)
                            if (not stat.S_ISREG(opened.st_mode) or
                                    (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)):
                                raise OSError("root index changed while being opened")
                            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                                text = stream.read()
                        finally:
                            os.close(fd)
                        after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                        public_dir = os.stat(wiki_dir)
                        if ((after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino) or
                                (public_dir.st_dev, public_dir.st_ino) != (directory.st_dev, directory.st_ino)):
                            raise OSError("root index path changed while being read")
                        break
                else:
                    return None, None
        finally:
            os.close(dir_fd)
    except (OSError, UnicodeError) as exc:
        return None, f"cannot read root index frontmatter: {exc}"
    if not _has_frontmatter_delimiters(text):
        if text.lstrip("\ufeff").startswith("---"):
            return None, "invalid root index frontmatter: invalid opening delimiter"
        return None, None
    data, error = _parse_frontmatter_yaml(text)
    if error:
        return None, f"invalid root index frontmatter: {error}"
    if not isinstance(data, dict):
        return None, "invalid root index frontmatter: expected a YAML mapping"
    if "okf_version" not in data:
        return None, None
    version = data["okf_version"]
    if version not in _SUPPORTED_VERSIONS:
        return None, f"invalid root index frontmatter: {_INVALID_VERSION}"
    return version, None


def _bundle_version(file_path: Path, wiki_dir: Path | None = None) -> str | None:
    """Return the declared version for read-only reporting, if available."""
    return _bundle_version_info(file_path, wiki_dir)[0]


def _has_frontmatter_delimiters(content: str) -> bool:
    """Check if content starts with YAML frontmatter delimiters."""
    stripped = content.lstrip("\ufeff")  # strip BOM if present
    return re.match(r"\A---[ \t]*\r?\n", stripped) is not None


def _frontmatter_offsets(content: str) -> tuple[tuple[int, int, int] | None, str | None]:
    """Return YAML start/end and the closing delimiter end in the original text."""
    stripped = content.lstrip("\ufeff")
    opening = re.match(r"\A---[ \t]*\r?\n", stripped)
    if opening is None:
        return None, "no YAML frontmatter delimiters found"
    rest = stripped[opening.end():]
    closing = re.search(r"(?m)^---[ \t]*(?:\r?\n|$)", rest)
    if closing is None:
        return None, "unclosed YAML frontmatter (no closing '---' found)"
    start = len(content) - len(stripped) + opening.end()
    return (start, start + closing.start(), start + closing.end()), None


def _frontmatter_span(content: str) -> tuple[tuple[int, int] | None, str | None]:
    """Return the YAML text offsets, retaining the existing editor API."""
    offsets, error = _frontmatter_offsets(content)
    return (offsets[:2] if offsets else None), error


def _parse_frontmatter_yaml(content: str) -> tuple[dict | None, str | None]:
    """Parse frontmatter YAML. Returns (parsed_dict, error_message)."""
    span, error = _frontmatter_span(content)
    if span is None:
        return None, error

    yaml_str = content[span[0]:span[1]]

    if yaml is None:
        return None, "Python environment problem: yaml library not available (install PyYAML)"

    try:
        if re.search(r"(?m)^\.\.\.[ \t]*(?:\r?\n|$)", yaml_str):
            return None, "YAML parse error: document end marker is not a frontmatter delimiter"
        data = yaml.load(yaml_str, Loader=_UniqueKeyLoader)
    except (yaml.YAMLError, ValueError) as e:
        line_info = ""
        # problem_mark and problem are dynamic attributes on YAMLError
        mark = getattr(e, "problem_mark", None)
        if mark is not None:
            line_info = f" at line {mark.line + 1}"
        else:
            prob = getattr(e, "problem", None)
            if prob is not None:
                line_info = f": {prob}"
        problem = getattr(e, "problem", None)
        detail = f": {problem}" if problem else ""
        return None, f"YAML parse error{line_info}{detail}"

    return data, None


# Optional per-page retrieval exclusion, from the least to the most restrictive value.
RETRIEVAL_POLICY_KEY = "x-osb-retrieval"
RETRIEVAL_POLICIES = ("no-recall", "no-search", "withdrawn")
_POLICY_LINE = re.compile(r"(?im)^[ \t]*[\"']?x-osb-retrieval[\"']?[ \t]*:")


def _policy_keys(data: dict) -> list:
    """Top-level keys that name the policy, misspelled case included."""
    return [key for key in data if isinstance(key, str) and key.strip().casefold() == RETRIEVAL_POLICY_KEY]


def retrieval_policy(content: str) -> str | None:
    """The page's retrieval policy, or None when it declares none.

    A declaration that cannot be understood (unknown value, wrong key case, invalid or
    unclosed frontmatter) counts as ``withdrawn``: a typo must not expose the page.
    The key must be written literally; it is never inferred from other metadata.
    """
    if RETRIEVAL_POLICY_KEY not in content.casefold():
        return None
    # Every reader must agree, whether or not it opened the page with universal newlines.
    content = re.sub(r"\r\n?", "\n", content)
    if not _has_frontmatter_delimiters(content):
        return None
    span, _ = _frontmatter_span(content)
    block = content if span is None else content[span[0]:span[1]]
    if RETRIEVAL_POLICY_KEY not in block.casefold():
        return None
    if span is None:
        return "withdrawn" if _POLICY_LINE.search(block) else None
    try:
        data, error = _parse_frontmatter_yaml(content)
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError):
        # PyYAML constructors leak these for invalid explicitly tagged scalars and deep nesting.
        data, error = None, "invalid frontmatter"
    if data is None and not error:
        return None  # an empty block, for example one that only holds comments
    if error or not isinstance(data, dict):
        return "withdrawn"
    keys = _policy_keys(data)
    if not keys:
        return None
    value = data.get(RETRIEVAL_POLICY_KEY)
    return value if keys == [RETRIEVAL_POLICY_KEY] and value in RETRIEVAL_POLICIES else "withdrawn"


def _validate_evidence_keys(errors: list[dict[str, str]], data: dict) -> None:
    """Refuse a page ID or dependency declaration that the evidence reports refuse to read.

    The package scripts own both rules; they are loaded only for a page that uses one of the keys.
    """
    used = [key for key in ("x-page-id", "x-evidence-dependencies") if key in data]
    if not used:
        return
    scripts = Path(__file__).resolve().parents[4] / "scripts"
    if not (scripts / "evidence_dependencies.py").is_file():
        errors.extend({"field": key, "message": f"'{key}' cannot be checked: this middleware copy is outside the package"}
                      for key in used)
        return
    if str(scripts) not in sys.path:
        sys.path.append(str(scripts))
    from evidence_dependencies import dependencies
    from page_identity import valid_id

    if "x-page-id" in data and not valid_id(data["x-page-id"]):
        errors.append({"field": "x-page-id",
                       "message": "'x-page-id' must be a string of 1-128 ASCII letters, digits, '.', '_' or '-' "
                       "that starts with a letter or digit"})
    try:
        dependencies(data)
    except ValueError:
        errors.append({"field": "x-evidence-dependencies",
                       "message": "'x-evidence-dependencies' must be a list of at most 100 unique entries, each "
                       "{page: wiki/...md} with optional pageId and hash (64 lowercase hex digits), or {source: source-<24 hex digits>}"})


def _validate_frontmatter(
    data: object,
    filename: str,
    file_path: Path,
    bundle_version: str | None = None,
    warnings: list[dict[str, str]] | None = None,
    wiki_dir: Path | None = None,
) -> list[dict[str, str]]:
    """Validate parsed frontmatter against OKF rules.

    `bundle_version` is the bundle's declared `okf_version`; the v0.3-only
    strictness applies only when it is "0.3". When `warnings` is a list, a
    page without a `type` is a non-concept (OKF §3.2) and is reported there
    instead of as an error. `wiki_dir` is the bundle root, used under 0.3 to
    tell the root index from a nested one.

    Returns a list of error dicts with 'field' and 'message' keys.
    """
    errors: list[dict[str, str]] = []
    strict = bundle_version == _STRICT_VERSION

    # log.md has no frontmatter at all (OKF §9), whatever its shape.
    if in_set(filename, APPEND_ONLY_WIKI_FILES):
        return [
            {
                "field": "frontmatter",
                "message": f"{filename} must have no frontmatter (OKF §9)",
            }
        ]

    # Must be a YAML mapping
    if not isinstance(data, dict):
        errors.append(
            {
                "field": "frontmatter",
                "message": "frontmatter must be a YAML mapping (dict), "
                f"got {type(data).__name__}",
            }
        )
        return errors

    # Special handling for index.md
    if in_set(filename, {"index.md"}):
        is_root = _is_root_level_index(file_path, wiki_dir if strict else None)
        if is_root:
            # Root-level index.md carries the bundle metadata (OKF §8.1):
            # okf_version, title, description, license, and extension keys.
            if "okf_version" in data and data["okf_version"] not in _SUPPORTED_VERSIONS:
                errors.append(
                    {
                        "field": "okf_version",
                        "message": _INVALID_VERSION,
                    }
                )
            for field in ("title", "description", "license"):
                _validate_optional_field(errors, data, field, str)
        else:
            # Subdirectory index.md must have NO frontmatter
            if data:
                errors.append(
                    {
                        "field": "frontmatter",
                        "message": "subdirectory index.md must have no frontmatter",
                    }
                )
        return errors

    # All other .md files: type is REQUIRED. For a page already in the bundle
    # (warnings is a list), a missing or empty type means "not a concept".
    type_value = data.get("type")
    if type_value is None or (isinstance(type_value, str) and not type_value.strip()):
        if warnings is not None:
            warnings.append(
                {
                    "field": "type",
                    "message": "not a concept: frontmatter has no 'type' (OKF §3.2)",
                }
            )
        elif "type" not in data:
            errors.append(
                {"field": "type", "message": "required field 'type' is missing"}
            )
        else:
            errors.append(
                {"field": "type", "message": "'type' must be a non-empty string"}
            )
    elif not isinstance(type_value, str):
        errors.append(
            {"field": "type", "message": "'type' must be a non-empty string"}
        )

    # Staleness signal. OKF (v0.2 and v0.3) makes `type` the only required field and
    # records last content change as `generated.at`; this vault keeps
    # `last_updated` as a recommended producer extension and still authors it,
    # but validation no longer *requires* it — an imported conformant OKF page
    # that lacks it must still validate (dual-read). Legacy `updated` is
    # accepted, not nagged.
    _validate_staleness(errors, data)

    # OKF optional families — validated leniently. Per OKF §11, consumers
    # MUST NOT reject documents for unrecognized fields, so these only flag a
    # clearly wrong shape, never absence.
    _validate_optional_field(errors, data, "title", str)
    _validate_optional_field(errors, data, "description", str)
    _validate_optional_field(errors, data, "source_url", str)  # legacy v0.1
    _validate_optional_field(errors, data, "resource", str)
    _validate_optional_field(errors, data, "status", str)
    _validate_actor_stamp(errors, data, "generated", strict=strict)
    _validate_verified(errors, data, strict=strict)
    _validate_sources(errors, data, strict=strict)
    _validate_date_field(errors, data, "stale_after", strict=strict)
    _validate_tags(errors, data)
    _validate_timestamp(errors, data)
    policy_keys = _policy_keys(data)
    if policy_keys and (policy_keys != [RETRIEVAL_POLICY_KEY] or data[RETRIEVAL_POLICY_KEY] not in RETRIEVAL_POLICIES):
        errors.append({"field": RETRIEVAL_POLICY_KEY,
                       "message": f"'{RETRIEVAL_POLICY_KEY}' must be one of {', '.join(RETRIEVAL_POLICIES)}; "
                       "until it is corrected the page is treated as withdrawn"})
    _validate_evidence_keys(errors, data)
    if strict:
        # v0.3 only: a v0.2 vault may hold any value under these extension-shaped keys.
        if not _blank(data.get("superseded_by")):
            _validate_optional_field(errors, data, "superseded_by", str)
        _validate_usage_window(errors, data, "usage_window")

    return errors


def _validate_staleness(errors: list[dict[str, str]], data: dict) -> None:
    """Format-check the staleness fields when present. None is required."""
    if "last_updated" in data:
        _validate_date_like(errors, data, "last_updated")
    if "updated" in data:  # legacy v0.1 spelling, accepted under dual-read
        _validate_date_like(errors, data, "updated")


def _validate_date_field(
    errors: list[dict[str, str]], data: dict, field: str, strict: bool = False
) -> None:
    """Format-check an optional date-like field when present."""
    if field in data:
        _validate_date_like(errors, data, field, strict=strict)


def _blank(value: object) -> bool:
    """OKF §11.2: null and an empty string are the same as an absent key."""
    return value is None or (isinstance(value, str) and not value.strip())


def _validate_actor_stamp(
    errors: list[dict[str, str]],
    data: dict,
    field: str,
    strict: bool = False,
    require_both: bool = False,
) -> None:
    """Validate an OKF actor stamp: a mapping with `by`/`at`.

    Shape is `{ by: <actor>, at: <timestamp> }` (OKF §5.2/§7). Both keys are
    optional unless `require_both` (a v0.3 `verified` event, §5.2); only
    obviously-wrong types are flagged otherwise. Unknown keys are extension
    keys (§4.1) and are never flagged.
    """
    if field not in data:
        return
    val = data[field]
    if not isinstance(val, dict):
        errors.append(
            {
                "field": field,
                "message": f"'{field}' must be a mapping like "
                f"{{ by, at }}, got {type(val).__name__}",
            }
        )
        return
    if require_both:
        for key in ("by", "at"):
            if _blank(val.get(key)):
                errors.append(
                    {
                        "field": f"{field}.{key}",
                        "message": f"'{field}.{key}' is required (OKF v0.3 §5.2)",
                    }
                )
    if "by" in val and not isinstance(val["by"], str):
        errors.append(
            {"field": f"{field}.by", "message": f"'{field}.by' must be a string"}
        )
    if "at" in val and not (require_both and _blank(val["at"])):
        _validate_date_like(errors, val, "at", strict=strict)


def _validate_verified(
    errors: list[dict[str, str]], data: dict, strict: bool = False
) -> None:
    """Validate `verified`: a single actor stamp or a list of them (OKF §5.3)."""
    if "verified" not in data:
        return
    val = data["verified"]
    if isinstance(val, list):
        for i, entry in enumerate(val):
            _validate_actor_stamp(
                errors, {f"verified[{i}]": entry}, f"verified[{i}]",
                strict=strict, require_both=strict,
            )
        return
    _validate_actor_stamp(
        errors, data, "verified", strict=strict, require_both=strict
    )


def _validate_usage_window(
    errors: list[dict[str, str]], data: dict, field: str
) -> None:
    """v0.3 `usage_window`: a `{ from, to }` mapping of timestamps (OKF §5)."""
    if _blank(data.get(field)):
        return
    window = data[field]
    if not isinstance(window, dict):
        errors.append(
            {
                "field": field,
                "message": f"'{field}' must be a mapping like "
                f"{{ from, to }}, got {type(window).__name__}",
            }
        )
        return
    for key in ("from", "to"):
        if not _blank(window.get(key)):
            _validate_date_like(errors, window, key, strict=True, label=f"{field}.{key}")


_LEGACY_SOURCES = (
    "a v0.3 bundle needs each source as a mapping with 'resource' "
    "(OKF v0.3 §5.1); run okf-upgrade to migrate legacy string sources"
)


def _validate_sources(
    errors: list[dict[str, str]], data: dict, strict: bool = False
) -> None:
    """Validate the `sources` field.

    OKF v0.2 shape is a list of mappings, each with at least `id` or
    `resource` (§5.1); v0.3 requires `resource` in every mapping. Legacy v0.1
    scalar or string-list values are accepted unchanged under v0.2 dual-read
    and refused under v0.3, which needs mappings (`okf-upgrade` migrates them).
    """
    if "sources" not in data:
        return
    val = data["sources"]
    if isinstance(val, str):  # legacy scalar
        if strict:
            errors.append({"field": "sources", "message": _LEGACY_SOURCES})
        return
    if not isinstance(val, list):
        errors.append(
            {
                "field": "sources",
                "message": "'sources' must be a list (of mappings, or legacy "
                f"strings), got {type(val).__name__}",
            }
        )
        return
    for i, entry in enumerate(val):
        if isinstance(entry, str) and not strict:  # legacy string-list
            continue
        if strict and not isinstance(entry, dict):
            errors.append(
                {
                    "field": f"sources[{i}]",
                    "message": f"{_LEGACY_SOURCES}, got {type(entry).__name__}",
                }
            )
            continue
        if not isinstance(entry, dict):
            errors.append(
                {
                    "field": f"sources[{i}]",
                    "message": "each source must be a mapping (or legacy "
                    f"string), got {type(entry).__name__}",
                }
            )
            continue
        if strict:
            if _blank(entry.get("resource")):
                errors.append(
                    {
                        "field": f"sources[{i}]",
                        "message": "each source mapping needs 'resource' "
                        "(OKF v0.3 §5.1)",
                    }
                )
            if not _blank(entry.get("last_modified")):
                _validate_date_like(
                    errors, entry, "last_modified", strict=True,
                    label=f"sources[{i}].last_modified",
                )
            _validate_usage_window(errors, entry, "usage_window")
        elif "id" not in entry and "resource" not in entry:
            errors.append(
                {
                    "field": f"sources[{i}]",
                    "message": "each source mapping needs at least 'id' or "
                    "'resource'",
                }
            )


def _validate_date_like(
    errors: list[dict[str, str]],
    data: dict,
    field: str,
    strict: bool = False,
    label: str | None = None,
) -> None:
    """Accept an ISO 8601 string or a YAML-parsed date/datetime.

    `strict` is the OKF v0.3 §5 timestamp rule: a date-only value, or a
    date-time with an offset (`Z` or ±hh:mm), as a string or YAML-native value.
    A naive date-time fails. Otherwise the v0.2 leniency applies (offset
    optional), which also accepts date-only values.
    """
    import datetime

    val = data[field]
    if strict:
        if _blank(val):  # §5.5 / §11.2: null and "" are the same as absent
            return
        if isinstance(val, datetime.datetime):
            valid = val.tzinfo is not None and val.utcoffset() is not None
        elif isinstance(val, datetime.date):
            valid = True
        else:
            valid = isinstance(val, str) and _rfc3339(val)
        if not valid:
            errors.append(
                {
                    "field": label or field,
                    "message": f"'{label or field}' must be a date "
                    f"(YYYY-MM-DD) or a date-time with an offset "
                    f"(Z or ±hh:mm), got: {val!r}",
                }
            )
        return
    if isinstance(val, (datetime.datetime, datetime.date)):
        return
    if not isinstance(val, str) or not _ISO8601_RE.match(val):
        errors.append(
            {
                "field": field,
                "message": f"'{field}' must be an ISO 8601 date "
                f"(YYYY-MM-DD), got: {val!r}",
            }
        )


def _validate_optional_field(
    errors: list[dict[str, str]],
    data: dict,
    field: str,
    expected_type: type,
) -> None:
    """Validate an optional field if present in data."""
    if field not in data:
        return
    val = data[field]
    if not isinstance(val, expected_type):
        errors.append(
            {
                "field": field,
                "message": f"'{field}' must be a {expected_type.__name__}, "
                f"got {type(val).__name__}",
            }
        )


def _validate_tags(errors: list[dict[str, str]], data: dict) -> None:
    """Validate the 'tags' field if present."""
    if "tags" not in data:
        return
    tags = data["tags"]
    if not isinstance(tags, list):
        errors.append(
            {
                "field": "tags",
                "message": f"'tags' must be a list, got {type(tags).__name__}",
            }
        )
        return
    for i, tag in enumerate(tags):
        if not isinstance(tag, str):
            errors.append(
                {
                    "field": f"tags[{i}]",
                    "message": f"each tag must be a string, "
                    f"got {type(tag).__name__}",
                }
            )


_ISO8601_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}"
    r"(T\d{2}:\d{2}:\d{2}"
    r"(\.\d+)?"
    r"(Z|[+-]\d{2}:\d{2})?)?$"
)


# OKF v0.3 §5: RFC 3339 `full-date`, or `date-time` with a required offset.
# RFC 3339 allows lowercase `t` and `z`; the calendar values are checked below.
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}"
    r"([Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2}))?$"
)


def _rfc3339(value: str) -> bool:
    """A well-formed RFC 3339 date or offset date-time that exists on the calendar."""
    import datetime

    if _RFC3339_RE.match(value) is None:
        return False
    normalized = value.upper()
    try:
        if "T" in normalized:
            datetime.datetime.fromisoformat(normalized)
        else:
            datetime.date.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def _validate_timestamp(errors: list[dict[str, str]], data: dict) -> None:
    """Validate the 'timestamp' field if present."""
    if "timestamp" not in data:
        return
    ts = data["timestamp"]
    # YAML automatically parses ISO 8601 strings into datetime objects;
    # accept these as valid (they're valid ISO 8601 by construction)
    import datetime
    if isinstance(ts, (datetime.datetime, datetime.date)):
        return
    if not isinstance(ts, str):
        errors.append(
            {
                "field": "timestamp",
                "message": f"'timestamp' must be a string or ISO 8601 datetime, "
                f"got {type(ts).__name__}",
            }
        )
        return
    if not _ISO8601_RE.match(ts):
        errors.append(
            {
                "field": "timestamp",
                "message": f"'timestamp' is not a valid ISO 8601 string: "
                f"'{ts[:80]}{'...' if len(ts) > 80 else ''}'",
            }
        )


def _detect_frontmatter_no_yaml(content: str) -> list[dict[str, str]]:
    """Basic frontmatter detection when yaml library is unavailable.

    This is a degraded mode — we can only detect the presence of delimiters
    but cannot parse or validate YAML structure.
    """
    errors: list[dict[str, str]] = []
    stripped = content.lstrip("\ufeff")
    if not stripped.startswith("---"):
        errors.append(
            {
                "field": "frontmatter",
                "message": "no frontmatter delimiters found",
            }
        )
    else:
        errors.append(
            {
                "field": "yaml",
                "message": "Python environment problem: yaml library not available — "
                "cannot validate frontmatter content (install PyYAML)",
            }
        )
    return errors


def _result(errors: list, warnings: list | None = None) -> dict:
    return {"valid": not errors, "errors": errors, "warnings": warnings or []}


def validate_file(
    file_path: str, wiki_dir: str | None = None, existing: bool = False
) -> dict:
    """Validate a markdown file against OKF rules.

    `wiki_dir` is the bundle root whose index.md declares the bundle version;
    by default it is the outermost enclosing `wiki/` directory that holds a root
    index.md. `existing` is
    for a page already in the bundle: a page without frontmatter or `type` is
    not a concept (OKF §3.2) and warns instead of failing. The write path
    leaves it False so an agent-authored page without them is refused.

    Returns a dict with 'valid' (bool), 'errors' (list) and 'warnings' (list).
    """
    path = Path(file_path)

    # Check extension
    if path.suffix.lower() != ".md":
        return _result(
            [
                {
                    "field": "file",
                    "message": f"not a markdown file (suffix: "
                    f"'{path.suffix}')",
                }
            ]
        )

    filename = path.name
    bundle = Path(wiki_dir) if wiki_dir else _find_wiki_dir(path)
    version, root_error = _bundle_version_info(path, bundle)
    if root_error:
        return _result([{"field": "root index", "message": root_error}])

    # Read file content
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _result(
            [{"field": "file", "message": f"file not found: {file_path}"}]
        )
    except UnicodeDecodeError as e:
        return _result(
            [{"field": "file", "message": f"cannot read file as UTF-8: {e}"}]
        )

    reserved = in_set(filename, RESERVED_WIKI_FILES)

    # Reserved files (index.md, log.md) may or may not need frontmatter
    if reserved and not _has_frontmatter_delimiters(content):
        return _result([])

    # All other .md files MUST have frontmatter (a non-concept warns instead
    # when the page already exists in the bundle)
    if not reserved and not _has_frontmatter_delimiters(content):
        if existing:
            return _result(
                [],
                [
                    {
                        "field": "frontmatter",
                        "message": "not a concept: no YAML frontmatter (OKF §3.2)",
                    }
                ],
            )
        return _result(
            [
                {
                    "field": "frontmatter",
                    "message": "file must have YAML frontmatter delimited by '---'",
                }
            ]
        )

    # Parse frontmatter
    if yaml is None:
        return _result(_detect_frontmatter_no_yaml(content))

    data, parse_err = _parse_frontmatter_yaml(content)
    if parse_err:
        return _result([{"field": "yaml", "message": parse_err}])

    warnings: list[dict[str, str]] | None = [] if existing else None
    errors = _validate_frontmatter(
        data,
        filename,
        path,
        version,
        warnings,
        bundle,
    )
    return _result(errors, warnings)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate one OKF wiki page")
    parser.add_argument("file", help="path to the .md file")
    parser.add_argument("--wiki", help="bundle root (wiki directory) that "
                        "declares okf_version; default: outermost enclosing wiki/ "
                        "with a root index.md")
    parser.add_argument("--existing", action="store_true",
                        help="the page is already in the bundle: a page "
                        "without frontmatter or type warns instead of failing")
    args = parser.parse_args()

    file_path = args.file

    if not file_path.lower().endswith(".md"):
        result = {
            "valid": False,
            "errors": [
                {
                    "field": "file",
                    "message": f"not a markdown file (.md extension required)",
                }
            ],
        }
        print(json.dumps(result), file=sys.stderr)
        return 2

    result = validate_file(file_path, args.wiki, args.existing)
    print(json.dumps(result), file=sys.stderr)

    if result["valid"]:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
