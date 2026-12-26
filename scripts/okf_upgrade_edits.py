"""Minimal frontmatter text edits for `okf-upgrade` (OKF 0.2 to 0.3).

Every step computes edits against the page's original text: replacing the
exact span of one scalar, or inserting whole lines. A value that does not
change is never re-serialized, so comments, quoting, key order, flow mappings,
nested unknown keys, CRLF and a BOM survive byte for byte. PyYAML (the parser
validate.py uses) supplies the node positions. A page that cannot be edited
safely as text is reported for a manual edit instead of being re-serialized,
and every edited page must re-parse to exactly the intended structure.
"""
from __future__ import annotations

import copy
import datetime
import json
import posixpath
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from module_loading import load_source

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
LINT = load_source("okf_upgrade_lint", str(PACKAGE_ROOT / "skills/wiki/scripts/okf_mw/lint.py"))
VALIDATE = LINT.validator_module()
yaml = VALIDATE.yaml

TARGET = "0.3"
OFFSET_RE = re.compile(r"Z|[+-]\d{2}:\d{2}")
NAIVE_DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?")
KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
LINK_RE = re.compile(
    r"\[(?P<title>[^\[\]\\]*)\]\((?P<dest><[^<>]*>|[^()\s<>]*)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)"
)
# A bare `sources` string is a resource only when it is plainly a URI: any `scheme://` (https, http, ftp, file, ...)
# or one of the few registered or conventional schemes written without `//`. Any other `word:text` (`Interview:alice`,
# `github:org/repo`, `Smith:2020`) is a label or citation, not an address, so it stays plain text and is listed.
URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+|(?:mailto|urn|doi):\S+", re.IGNORECASE)
PREFIX = "x-osb-"
# Top-level keys the package or Obsidian reads unprefixed (found by grepping scripts/ and skills/wiki/scripts/okf_mw/
# and the vault-extension list in skills/wiki/references/frontmatter.md): `x-keys` must not rename them.
PACKAGE_READ_KEYS = {
    "last_updated": "validate.py checks its format and staleness reports use it",
    "updated": "validate.py checks its format (legacy spelling of last_updated)",
    "source_url": "validate.py reads it (legacy v0.1)",
    "secretScan": "secret_scan.py reads `secretScan: allow`",
    "claims": "evidence_reports.py and source_drift.py read it",
    "related": "obsidian_compat.py reads its links",
    "link": "obsidian_compat.py reads its links",
    "links": "obsidian_compat.py reads its links",
    "descriptions": "obsidian_compat.py reads it",
    "navigation_description": "obsidian_compat.py reads it",
    "aliases": "Obsidian reads it for link resolution, and the vault relies on it",
    "cssclasses": "Obsidian reads it",
    "recall_triggers": "a documented vault extension the vault relies on",
    "created": "a documented vault extension (freshness baseline)",
    "created_date": "a documented vault extension (freshness baseline)",
    "timestamp": "a documented vault extension (legacy)",
}


@dataclass
class Edit:
    start: int
    end: int
    text: str
    step: str
    summary: str


@dataclass
class Draft:
    """Edits, the structure they must produce, and what could not be done for one page."""

    edits: list[Edit] = field(default_factory=list)
    patches: list[tuple[str, Callable[[dict], None]]] = field(default_factory=list)
    manual: list[dict[str, str]] = field(default_factory=list)
    touched_timestamps: list[tuple] = field(default_factory=list)

    def edit(self, start: int, end: int, text: str, step: str, summary: str) -> None:
        self.edits.append(Edit(start, end, text, step, summary))

    def patch(self, step: str, patch: Callable[[dict], None]) -> None:
        self.patches.append((step, patch))

    def needs_manual(self, step: str, reason: str) -> None:
        """List a step for a manual edit; none of its edits are made (the other steps' edits stand)."""
        self.manual.append({"step": step, "reason": reason})
        self.edits = [edit for edit in self.edits if edit.step != step]
        self.patches = [item for item in self.patches if item[0] != step]


class Page:
    """One page's text, parsed frontmatter and YAML node positions."""

    def __init__(self, rel: str, text: str) -> None:
        self.rel, self.text = rel, text
        self.data: dict | None = None
        self.error: str | None = None
        self.unsafe: str | None = None  # why no text edit is safe, when the page parses
        self.top: dict[str, tuple[Any, Any]] = {}
        self.root: Any = None
        self.start = self.end = 0
        span, error = VALIDATE._frontmatter_span(text)
        if span is None:
            self.error = error
            return
        self.start, self.end = span
        data, error = VALIDATE._parse_frontmatter_yaml(text)
        if error is not None or not isinstance(data, dict):
            self.error = error or "frontmatter is not a mapping"
            return
        self.data = data
        body = text[self.start:self.end]
        try:
            anchored = any(getattr(event, "anchor", None) for event in yaml.parse(body, Loader=yaml.SafeLoader))
            self.root = yaml.compose(body, Loader=yaml.SafeLoader)
        except yaml.YAMLError as exc:
            self.error = f"YAML parse error: {exc}"
            return
        if anchored:
            self.unsafe = "frontmatter uses YAML anchors or aliases"
        elif not isinstance(self.root, yaml.MappingNode) or self.root.flow_style:
            self.unsafe = "top-level frontmatter mapping is in flow style"
        else:
            seen: set[str] = set()
            for key, value in self.root.value:
                if isinstance(key, yaml.ScalarNode) and key.tag == "tag:yaml.org,2002:str":
                    if key.value in seen:
                        self.unsafe = f"duplicate key {key.value!r}"
                    seen.add(key.value)
                    self.top[key.value] = (key, value)

    def abs(self, mark: Any) -> int:
        return self.start + mark.index

    def line_end(self, index: int) -> int:
        return self.text.index("\n", index) + 1

    def eol_at(self, index: int) -> str:
        newline = self.text.find("\n", index)
        return "\r\n" if newline > 0 and self.text[newline - 1] == "\r" else "\n"

    def node_at(self, path: tuple) -> Any:
        """The YAML node at a key/index path into the parsed frontmatter, or None."""
        node: Any = self.top[path[0]][1] if path[0] in self.top else None
        for part in path[1:]:
            if isinstance(node, yaml.SequenceNode) and isinstance(part, int):
                node = node.value[part] if part < len(node.value) else None
            elif isinstance(node, yaml.MappingNode):
                matches = [value for key, value in node.value if isinstance(key, yaml.ScalarNode) and key.value == part]
                node = matches[0] if len(matches) == 1 else None
            else:
                return None
        return node


def simple(node: Any) -> bool:
    """A single-line plain, single- or double-quoted scalar: one span replaces it."""
    return (isinstance(node, yaml.ScalarNode) and node.style in (None, "'", '"')
            and node.start_mark.line == node.end_mark.line)


def render_scalar(value: str) -> str:
    """`value` as a YAML scalar for a block mapping value: plain when it round-trips, else double-quoted."""
    if re.fullmatch(r"[\w./](?:.*\S)?", value):
        try:
            if yaml.safe_load(f"k: {value}") == {"k": value}:
                return value
        except yaml.YAMLError:
            pass
    return json.dumps(value, ensure_ascii=False)


def get_in(data: Any, path: tuple) -> Any:
    for part in path:
        data = data[part]
    return data


def apply_edits(text: str, edits: list[Edit]) -> str:
    ordered = sorted(edits, key=lambda edit: (edit.start, edit.end))
    for left, right in zip(ordered, ordered[1:]):
        if right.start < left.end:
            raise ValueError("overlapping edits")
    for edit in reversed(ordered):
        text = text[:edit.start] + edit.text + text[edit.end:]
    return text


def describe(text: str, edit: Edit) -> dict[str, Any]:
    """The edit as the whole lines it touches, before and after (the reviewed before/after text)."""
    first = text.rfind("\n", 0, edit.start) + 1
    if edit.start == edit.end and first == edit.start:  # whole lines inserted before an existing line
        before, after = "", edit.text
    else:
        last = text.find("\n", edit.end)
        last = len(text) if last < 0 else last
        before = text[first:last]
        after = text[first:edit.start] + edit.text + text[edit.end:last]
    return {"step": edit.step, "summary": edit.summary, "line": text.count("\n", 0, first) + 1,
            "before": before.rstrip("\r"), "after": after.rstrip("\r\n")}


# -- steps ----------------------------------------------------------------------------

def plan_status(page: Page, ctx: Any, draft: Draft) -> None:
    old = LINT.status_outside_vocabulary(page.data)
    if old is None:
        return
    new = ctx.mapping["status"].get(old)
    if new is None:
        ctx.unmapped.setdefault(old, []).append(page.rel)
        return
    targets = ctx.mapping["supersededBy"]
    if old.strip().casefold() == "superseded" and new == "deprecated" and page.rel not in targets:
        ctx.needs_superseded_by.append(page.rel)  # held back: the owner names a successor, or null for none
        return
    pair = page.top.get("status")
    if pair is None or not simple(pair[1]):
        draft.needs_manual("status", "the status value is not a single-line scalar")
        return
    key_node, value_node = pair
    keep = ctx.mapping["keepOriginalAs"]
    target = targets.get(page.rel) if new == "deprecated" else None
    if target is not None:
        ctx.used_superseded_by.add(page.rel)
        outcome, hit = ctx.paths.resolve(target, False, page.rel, False)
        if outcome != "edge" or hit is None or not hit.casefold().endswith(".md"):
            ctx.invalid_superseded_by.append({"path": page.rel, "target": target})
            return
    add_keep = keep not in page.data
    if not add_keep and page.data[keep] != old:
        draft.needs_manual("status", f"{keep} already holds a different value")
        return
    add_target = target is not None and VALIDATE._blank(page.data.get("superseded_by"))
    if add_target and "superseded_by" in page.data:
        draft.needs_manual("status", "superseded_by is present but empty")
        return
    start, end = page.abs(value_node.start_mark), page.abs(value_node.end_mark)
    quote = value_node.style or ""
    draft.edit(start, end, f"{quote}{new}{quote}", "status", f"status: {old} -> {new}")
    lines = ([f"{keep}: {page.text[start:end]}"] if add_keep else []) + (
        [f"superseded_by: {render_scalar(target)}"] if add_target else [])
    if lines:
        at, eol, indent = page.line_end(end), page.eol_at(end), " " * key_node.start_mark.column
        draft.edit(at, at, "".join(indent + line + eol for line in lines), "status",
                   "keep the original status" + (" and set superseded_by" if add_target else ""))

    def patch(data: dict) -> None:
        items = list(data.items())
        data.clear()
        for name, value in items:
            data[name] = new if name == "status" else value
            if name == "status":
                if add_keep:
                    data[keep] = old
                if add_target:
                    data["superseded_by"] = target

    draft.patch("status", patch)


def convert_source(text: str, page: Page, ctx: Any) -> tuple[dict[str, str] | None, str | None]:
    """A legacy `sources` string as `{resource, title}`, or `(None, why it cannot be converted deterministically)`."""
    value = text.strip()
    link = LINK_RE.fullmatch(value)
    if link is None:
        if URL_RE.fullmatch(value) and not value.startswith("[["):
            return {"resource": value}, None
        return None, "plain text without a Markdown link or URL"
    destination = link["dest"][1:-1] if link["dest"].startswith("<") else link["dest"]
    destination = destination.replace(" ", "%20")
    if not destination:
        return None, "the link has no destination"
    # The resolver ignores a `#fragment`; a rewritten path must keep it. (A `?query` is part of the file name to the
    # v0.3 rule, so a link with one resolves only if such a file exists, and then `hit` already carries it.)
    fragment = destination[destination.index("#"):] if "#" in destination else ""
    outcome, hit = ctx.paths.resolve(destination, False, page.rel, ctx.fallback)
    if outcome == "broken":
        return None, f"the link target does not resolve: {destination}"
    if outcome == "fallback" and hit is not None:
        # Resolves only from the bundle root: write the path the v0.3 rule resolves from this file's directory.
        relative = posixpath.relpath(hit, posixpath.dirname(page.rel) or ".")
        destination = urllib.parse.quote(relative if relative.startswith(".") else "./" + relative, safe="/-._~") + fragment
    source = {"resource": destination}
    if link["title"].strip():
        source["title"] = link["title"].strip()
    return source, None


def plan_sources(page: Page, ctx: Any, draft: Draft) -> None:
    sources = page.data.get("sources")
    if isinstance(sources, list):
        for index, entry in enumerate(sources):
            if isinstance(entry, dict) and VALIDATE._blank(entry.get("resource")):
                ctx.sources_without_resource.append({"path": page.rel, "index": index})
    legacy = [(None if isinstance(sources, str) else index, entry)
              for index, entry in enumerate(sources if isinstance(sources, list) else [sources])
              if isinstance(entry, str)]
    if not legacy:
        return
    converted: dict[int | None, dict[str, str]] = {}
    unconvertible: list[dict[str, Any]] = []
    for index, entry in legacy:
        source, reason = convert_source(entry, page, ctx)
        if source is None:
            unconvertible.append({"index": index, "entry": entry, "reason": reason})
        else:
            converted[index] = source
    if isinstance(sources, list):
        unconvertible += [{"index": i, "entry": repr(e), "reason": "not a string or a mapping"}
                          for i, e in enumerate(sources) if not isinstance(e, (str, dict))]
    if unconvertible:
        ctx.unconvertible_sources.append({"path": page.rel, "entries": unconvertible})
        return
    pair = page.top.get("sources")
    if pair is None:
        draft.needs_manual("sources", "the sources key could not be located")
        return
    key_node, value_node = pair
    if isinstance(sources, str):
        if not simple(value_node):
            draft.needs_manual("sources", "the sources value is not a single-line scalar")
            return
        key_end = page.abs(key_node.end_mark)
        colon = re.compile(r"[ \t]*:").match(page.text, key_end)
        start, end = page.abs(value_node.start_mark), page.abs(value_node.end_mark)
        if colon is None or page.text[colon.end():start].strip(" \t"):
            draft.needs_manual("sources", "the sources value does not follow its key on the same line")
            return
        eol, column = page.eol_at(start), key_node.start_mark.column
        item = " " * (column + 2)
        lines = [f"{item}- resource: {render_scalar(converted[None]['resource'])}"]
        if "title" in converted[None]:
            lines.append(f"{item}  title: {render_scalar(converted[None]['title'])}")
        draft.edit(colon.end(), end, eol + eol.join(lines), "sources", "legacy sources string -> {resource, title} list")
        draft.patch("sources", lambda data: data.__setitem__("sources", [converted[None]]))
        return
    if not isinstance(value_node, yaml.SequenceNode) or value_node.flow_style:
        draft.needs_manual("sources", "sources is a flow-style list; rewrite it by hand")
        return
    for index, source in converted.items():
        node = value_node.value[index]
        if not simple(node):
            draft.needs_manual("sources", f"sources[{index}] is not a single-line scalar")
            return
        start, end = page.abs(node.start_mark), page.abs(node.end_mark)
        eol, indent = page.eol_at(start), " " * node.start_mark.column
        text = f"resource: {render_scalar(source['resource'])}"
        if "title" in source:
            text += f"{eol}{indent}title: {render_scalar(source['title'])}"
        draft.edit(start, end, text, "sources", f"sources[{index}]: legacy string -> {{resource, title}}")

    def patch(data: dict) -> None:
        for index, source in converted.items():
            data["sources"][index] = source

    draft.patch("sources", patch)


def zone(offset: str) -> datetime.timezone:
    if offset == "Z":
        return datetime.timezone.utc
    delta = datetime.timedelta(hours=int(offset[1:3]), minutes=int(offset[4:]))
    return datetime.timezone(-delta if offset[0] == "-" else delta)


def plan_timestamps(page: Page, ctx: Any, draft: Draft) -> None:
    for path in LINT.naive_timestamp_paths(page.data):
        value, field_name = get_in(page.data, path), LINT._dotted(path)
        naive = (value.tzinfo is None if isinstance(value, datetime.datetime)
                 else isinstance(value, str) and NAIVE_DATETIME_RE.fullmatch(value) is not None)
        shown = value.isoformat() if isinstance(value, datetime.datetime) else str(value)
        if not naive:
            ctx.unfixable_timestamps.append({"path": page.rel, "field": field_name, "value": shown})
        elif ctx.assume_offset is None:
            ctx.naive_timestamps.append({"path": page.rel, "field": field_name, "value": shown})
        else:
            node = page.node_at(path)
            if not simple(node):
                draft.needs_manual("timestamps", f"{field_name} is not a single-line scalar")
                return
            quoted = node.style is not None
            at = page.abs(node.end_mark) - (1 if quoted else 0)
            draft.edit(at, at, ctx.assume_offset, "timestamps", f"{field_name}: append offset {ctx.assume_offset}")
            draft.touched_timestamps.append(path)
            expected = value.replace(tzinfo=zone(ctx.assume_offset)) if isinstance(value, datetime.datetime) else value + ctx.assume_offset
            draft.patch("timestamps", lambda data, path=path, expected=expected: get_in(data, path[:-1]).__setitem__(path[-1], expected))


def plan_x_keys(page: Page, ctx: Any, draft: Draft) -> None:
    for name in ctx.mapping["renameKeys"]:
        if name not in page.data:
            continue
        new = PREFIX + name
        pair = page.top.get(name)
        if pair is None or not simple(pair[0]):
            draft.needs_manual("x-keys", f"the key {name} cannot be located as a plain key")
            return
        if new in page.data:
            draft.needs_manual("x-keys", f"{new} already exists")
            return
        draft.edit(page.abs(pair[0].start_mark), page.abs(pair[0].end_mark), new, "x-keys", f"rename {name} -> {new}")

        def patch(data: dict, name: str = name, new: str = new) -> None:
            items = list(data.items())
            data.clear()
            data.update((new if key == name else key, value) for key, value in items)

        draft.patch("x-keys", patch)


def plan_legacy_updated(page: Page, ctx: Any, draft: Draft) -> None:
    if "updated" not in page.data:
        return
    if "last_updated" in page.data:
        draft.needs_manual("legacy-updated", "last_updated already exists; resolve the conflict by hand")
        return
    pair = page.top.get("updated")
    if pair is None or not simple(pair[0]):
        draft.needs_manual("legacy-updated", "the updated key is not a single-line scalar")
        return
    key = pair[0]
    start, end = page.abs(key.start_mark), page.abs(key.end_mark)
    original = page.text[start:end]
    # Do not rewrite escaped or tagged spellings: only the literal key can be renamed safely.
    if original not in ("updated", "'updated'", '"updated"'):
        draft.needs_manual("legacy-updated", "the updated key has a nonliteral spelling")
        return
    draft.edit(start, end, original.replace("updated", "last_updated"), "legacy-updated", "rename updated -> last_updated")

    def patch(data: dict) -> None:
        items = list(data.items())
        data.clear()
        data.update(("last_updated" if name == "updated" else name, value) for name, value in items)

    draft.patch("legacy-updated", patch)


STEPS: dict[str, Callable[[Page, Any, Draft], None]] = {
    "status": plan_status, "sources": plan_sources, "timestamps": plan_timestamps, "x-keys": plan_x_keys, "legacy-updated": plan_legacy_updated,
}


def finish(page: Page, draft: Draft, ctx: Any) -> tuple[str | None, str | None]:
    """The page's new text, or `(None, why)`: it must re-parse to the intended structure and validate."""
    if page.unsafe is not None:
        return None, page.unsafe
    try:
        text = apply_edits(page.text, draft.edits)
    except ValueError as exc:
        return None, str(exc)
    # Parsed dicts hide a duplicate top-level key (the last one wins), so check the edited text itself.
    edited = Page(page.rel, text)
    if edited.error is not None or edited.unsafe is not None:
        return None, f"the edited frontmatter is not safe to write: {edited.error or edited.unsafe}"
    new_data, error = VALIDATE._parse_frontmatter_yaml(text)
    expected = copy.deepcopy(page.data)
    for _, patch in draft.patches:
        patch(expected)
    if error is not None or not isinstance(new_data, dict) or new_data != expected or list(new_data) != list(expected):
        return None, "the edit did not re-parse to the intended structure"
    if set(draft.touched_timestamps) & set(LINT.naive_timestamp_paths(new_data)):
        return None, "a timestamp is still rejected after appending the offset"
    for version in [ctx.declared] + ([TARGET] if ctx.version_step and ctx.declared != TARGET else []):
        errors = VALIDATE._validate_frontmatter(new_data, Path(page.rel).name, Path(page.rel), version, [], ctx.wiki_dir)
        if errors:
            return None, f"the edited page would fail validation under OKF {version or 'unversioned'}: " + "; ".join(
                f"{item['field']}: {item['message']}" for item in errors)
    return text, None


# -- version --------------------------------------------------------------------------

def plan_version(text: str) -> tuple[Edit | None, str | None, dict[str, Any] | None]:
    """`(edit, None, intended frontmatter)` setting `okf_version: "0.3"` in the root index text, with the rest of
    its frontmatter untouched; `(None, None, None)` when it already declares 0.3; `(None, why not, None)`."""
    bom = len(text) - len(text.lstrip("\ufeff"))
    if not VALIDATE._has_frontmatter_delimiters(text):
        eol = "\r\n" if text.split("\n", 1)[0].endswith("\r") else "\n"
        block = f'---{eol}okf_version: "{TARGET}"{eol}---{eol}'
        return Edit(bom, bom, block, "version", "declare okf_version " + TARGET), None, {"okf_version": TARGET}
    page = Page("index.md", text)
    if page.error is not None:
        return None, f"the root index.md frontmatter does not parse: {page.error}", None
    if page.unsafe is not None:
        return None, f"the root index.md cannot be edited as text: {page.unsafe}", None
    data = page.data
    if data.get("okf_version") == TARGET:
        return None, None, None
    summary = "set okf_version " + TARGET
    if "okf_version" in data:
        node = page.top["okf_version"][1]
        if not simple(node):
            return None, "okf_version in the root index.md is not a single-line scalar", None
        quote = "'" if node.style == "'" else '"'
        edit = Edit(page.abs(node.start_mark), page.abs(node.end_mark), f"{quote}{TARGET}{quote}", "version", summary)
        return edit, None, {**data, "okf_version": TARGET}
    eol = "\r\n" if text[page.start - 2:page.start] == "\r\n" else "\n"
    return (Edit(page.start, page.start, f'okf_version: "{TARGET}"{eol}', "version", summary), None,
            {"okf_version": TARGET, **data})
