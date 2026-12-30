"""Read-only, bounded wiki maintenance findings."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import stat
import sys

import maintenance_consolidation
import maintenance_evidence
import maintenance_hubs
import maintenance_relationships
import page_identity
import retrieval_filters
import retrieval_policy
import retrieval_reads
import wiki_catalog
from module_loading import load_source

MIDDLEWARE = Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw"
LINT = load_source("maintenance_lint", str(MIDDLEWARE / "lint.py"))
MAX_PAGES = 1000
MAX_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_FINDINGS = 10000
MAX_MESSAGE = 1000
# Bound repeated link-regex restarts in maintenance without changing lint.
MAX_LINK_SCAN_WORK = 100_000_000
# Two reads per page, each checking the terminal siblings twice. Reserve
# another million entries for parent-directory checks and unrelated siblings.
MAX_SIBLING_ENTRIES = 4 * MAX_PAGES * MAX_PAGES + 1000000
MODULES = (maintenance_consolidation, maintenance_hubs, maintenance_relationships, maintenance_evidence)
TYPES = ("consolidation", "hub", "relationship", "evidence")


class Budget:
    def __init__(self):
        self.bytes_left = MAX_BYTES
        self.entries = 0

    def entry(self):
        self.entries += 1
        if self.entries > MAX_SIBLING_ENTRIES:
            raise ValueError("maintenance scan entry limit exceeded")

    def file_size(self, size):
        if size > MAX_FILE_BYTES or size > self.bytes_left:
            raise ValueError("maintenance source size limit exceeded")

    def consume(self, size):
        self.bytes_left -= size


def _metadata(text, validator, *, strict=False):
    meta, error = validator._parse_frontmatter_yaml(text)
    if not error:
        if strict and meta is not None and not isinstance(meta, dict):
            raise ValueError("frontmatter must be a mapping")
        return meta if isinstance(meta, dict) else {}
    if strict and not validator._has_frontmatter_delimiters(text):
        return {}
    # Invalid unquoted YAML timestamps raise during construction. Retry with
    # the same duplicate-key-safe loader but retain timestamp scalars as text;
    # malformed YAML and all other invalid values still fail closed.
    span, span_error = validator._frontmatter_span(text)
    if span_error:
        if strict:
            raise ValueError("invalid frontmatter: " + span_error)
        return {}
    source = text[span[0]:span[1]]
    if re.search(r"(?m)^\.\.\.[ \t]*(?:\r?\n|$)", source):
        if strict:
            raise ValueError("invalid frontmatter document end marker")
        return {}
    class TimestampTextLoader(validator._UniqueKeyLoader):
        pass
    TimestampTextLoader.add_constructor("tag:yaml.org,2002:timestamp", lambda loader, node: loader.construct_scalar(node))
    try:
        meta = validator.yaml.load(source, Loader=TimestampTextLoader)
    except (validator.yaml.YAMLError, ValueError) as exc:
        if strict:
            raise ValueError("invalid frontmatter") from exc
        return {}
    if strict and meta is not None and not isinstance(meta, dict):
        raise ValueError("frontmatter must be a mapping")
    return meta if isinstance(meta, dict) else {}


def _index_paths(vault, budget):
    """Every index.md under wiki/, unsafe ones included, so links naming them are not resolved elsewhere."""
    root = os.path.realpath(vault)
    found = []
    for current, directories, files in os.walk(os.path.join(root, "wiki")):
        for name in directories + files:
            budget.entry()
            if LINT.path_identity(name) == "index.md":
                found.append(Path(current, name).relative_to(root).as_posix())
        directories[:] = [name for name in directories if retrieval_filters.visible_component(name)]
    return sorted(found)


def _read_index(vault, path, budget):
    """Bytes of a canonical index.md opened like a page, or None when that is not safely possible."""
    *parents, name = path.split("/")
    if name != "index.md" or not retrieval_filters.canonical_wiki_prefix("/".join(parents)):
        return None
    descriptors = []
    try:
        descriptors = retrieval_reads._open_root(Path(os.path.realpath(vault)))
        for part in parents:
            retrieval_reads._check_siblings(descriptors[-1], part, budget)
            descriptors.append(retrieval_reads._open_dir(descriptors[-1], part))
        retrieval_reads._check_siblings(descriptors[-1], name, budget)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptors[-1])
        descriptors.append(fd)
        before = os.fstat(fd)
        # A large listing stays unverified; the total byte limit still refuses the scan.
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_FILE_BYTES:
            return None
        budget.file_size(before.st_size)
        content = b""
        while len(content) < before.st_size:
            block = os.read(fd, before.st_size - len(content))
            if not block:
                break
            budget.consume(len(block))
            content += block
        after = os.stat(name, dir_fd=descriptors[-2], follow_symlinks=False)
        identity = lambda info: (info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return content if len(content) == before.st_size and identity(before) == identity(after) else None
    except (OSError, retrieval_reads.ReadError):
        return None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _journal_entries(ownership, root):
    """The ownership journal's entries, read without ownership.py's lock because taking it writes."""
    layout = ownership.state_layout.resolve(root, tolerate_unsafe_root=True)
    journal = layout.root / ownership.JOURNAL_NAME if layout.external else ownership.journal_location(root)
    if journal is None or not stat.S_ISDIR(os.lstat(journal.parent).st_mode):
        return {}
    fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return {}
        state = json.loads(stream.read(MAX_BYTES))
    if not isinstance(state, dict) or state.get("schema") != ownership.SCHEMA or not isinstance(state.get("entries"), dict):
        return {}
    return state["entries"]


def _named_index(link, by_identity):
    """The one index a Markdown link names by its exact path, or None.

    A Markdown path means one place, so a missing `topics/index.md` is not
    satisfied by `archive/topics/index.md`, and `/index.md` is never the index
    of the hub's own folder.
    """
    raw = link.file_part.strip().replace("\\", "/")
    raw += "index.md" if raw.endswith("/") else ""
    rooted = raw.lstrip("/")
    places = [posixpath.join("wiki" if raw.startswith("/") else posixpath.dirname(link.source), rooted)]
    if rooted.casefold().startswith("wiki/"):
        places.append(rooted)
    for place in places:
        named = LINT.path_identity(posixpath.normpath(place))
        found = by_identity.get(named, []) + by_identity.get(named + ".md", [])
        if found:
            return found[0] if len(found) == 1 else None
    return None


class _GeneratedIndexes:
    """Read-only recognition of package-generated indexes for one scan."""

    def __init__(self, vault, budget):
        self.vault, self.budget = vault, budget
        self.paths = _index_paths(vault, budget)
        self.by_identity = {}
        for path in self.paths:
            self.by_identity.setdefault(LINT.path_identity(path), []).append(path)
        self.accepted = {}  # path -> SHA-256, or None when unverified
        self.journal = None

    def verified(self, path):
        if path not in self.accepted:
            content = _read_index(self.vault, path, self.budget)
            owned = content is not None and self._owned(path, content)
            self.accepted[path] = hashlib.sha256(content).hexdigest() if owned else None
        return self.accepted[path] is not None

    def _owned(self, path, content):
        """sync.py's marker plus ownership.py's evidence: the journaled postimage or the committed bytes."""
        sys.path.insert(0, str(MIDDLEWARE))
        try:
            import ownership
            import sync
        finally:
            sys.path.pop(0)
        if (sync.GENERATED_MARKER + "\n").encode() not in content:
            return False
        root = os.path.realpath(self.vault)
        try:
            if self.journal is None:
                try:
                    self.journal = _journal_entries(ownership, root)
                except (FileNotFoundError, ValueError, RecursionError):
                    self.journal = {}
            entry = self.journal.get(path)
            if isinstance(entry, dict) and entry.get("path") == path and entry.get("after") == ownership.fingerprint(content):
                return True
            return ownership._matches_committed_baseline(root, path, content)
        except OSError:
            return False

    def recheck(self):
        if _index_paths(self.vault, self.budget) != self.paths:
            raise ValueError("wiki changed during maintenance scan")
        for path, digest in self.accepted.items():
            if digest is None:
                continue
            content = _read_index(self.vault, path, self.budget)
            if content is None or hashlib.sha256(content).hexdigest() != digest:
                raise ValueError("wiki changed during maintenance scan")


def scan(vault, *, include_links=True, strict_metadata=False):
    """Read every page. A page declaring a retrieval policy carries it as ``policy``; callers apply it."""
    paths, offset, snapshot = [], 0, None
    while True:
        result = wiki_catalog.catalog(vault, limit=100, offset=offset, expected_snapshot=snapshot)
        snapshot = result["snapshot"]
        paths.extend(result["paths"])
        if len(paths) > MAX_PAGES:
            raise ValueError("maintenance page limit exceeded")
        continuation = result["continuation"]
        if not continuation:
            break
        offset = continuation["offset"]
    budget = Budget()
    pages, parsed, hashes = {}, {}, []
    validator = LINT.validator_module()
    if validator.yaml is None:
        raise ValueError("PyYAML is required")
    for path in paths:
        raw, digest = retrieval_reads.read_snapshot(vault, path, budget=budget)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            text = raw.decode("utf-8-sig", "replace")
            if retrieval_policy.discoverable(text):
                if not strict_metadata:
                    raise
                raise ValueError(f"{path}: page is not valid UTF-8") from exc
        policy = retrieval_policy.policy(text)
        hidden = policy in page_identity.HIDDEN_POLICIES
        try:
            fm = LINT._parse_frontmatter(text)
            meta = _metadata(text, validator, strict=strict_metadata and not hidden)
        except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError) as exc:
            if hidden:
                # An excluded page must not be named by a refusal; it stays a link target by path.
                fm, meta = LINT._Frontmatter(True, frozenset(), (), len(text)), {}
            elif isinstance(exc, ValueError):
                raise ValueError(f"{path}: {exc}") from exc
            elif not strict_metadata or isinstance(exc, RecursionError):
                raise
            else:
                # PyYAML constructors leak these for invalid explicitly tagged scalars.
                raise ValueError(f"{path}: invalid frontmatter") from exc
        if not fm.aliases:
            aliases = []
            for key in ("alias", "aliases"):
                value = meta.get(key)
                if isinstance(value, str):
                    aliases.append(value)
                elif isinstance(value, list):
                    aliases.extend(item for item in value if isinstance(item, str))
            fm = LINT._Frontmatter(fm.present, fm.fields, tuple(sorted(set(aliases))), fm.end_offset)
        masked = ""
        if include_links and policy != "withdrawn" and meta.get("type") in ("hub", "index"):
            # Keep source offsets and line numbers aligned with the full page.
            body = maintenance_consolidation.mask_examples(text[fm.end_offset:])
            prefix = "".join(ch if ch in "\r\n" else " " for ch in text[:fm.end_offset])
            masked = prefix + body
        parsed[path] = LINT._Page(path, vault / path, text, masked, fm, frozenset(), frozenset(), True)
        pages[path] = {"text": text, "body": text[fm.end_offset:], "meta": meta, "links": [], "missing": 0}
        if policy:
            pages[path]["policy"] = policy
        hashes.append((path, digest))
    targets = [LINT._Target(path, vault / path, parsed[path]) for path in paths]
    indexes = None
    if include_links and any(page["meta"].get("type") in ("hub", "index") for page in pages.values()):
        # Index targets have no page: they are never links, findings pages or freshness evidence.
        indexes = _GeneratedIndexes(vault, budget)
        targets += [LINT._Target(path, vault / path, None) for path in indexes.paths]
    resolver = LINT._Resolver(targets, "wiki")
    for path in paths:
        if (not include_links or pages[path].get("policy") == "withdrawn"
                or pages[path]["meta"].get("type") not in ("hub", "index")):
            continue
        work = 0
        for line in parsed[path].masked.split("\n"):
            work += len(line) * line.count("[")
            if work > MAX_LINK_SCAN_WORK:
                raise ValueError("link scan work limit exceeded")
        links = set()
        for link in LINT._parse_links(parsed[path]):
            if link.markdown_relative and link.file_part.startswith(("./", "../")):
                directory_index = "index.md" if link.file_part.endswith("/") else ""
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), link.file_part + directory_index))
                candidates = resolver._exact(relative) if relative.startswith("wiki/") else []
            else:
                candidates = resolver.resolve(link)
            if len(candidates) == 1 and candidates[0].page:
                # A link to an excluded page is neither missing nor freshness evidence.
                if not page_identity.hidden(pages[candidates[0].path]):
                    links.add(candidates[0].path)
                continue
            # Wikilinks are vault-wide names, so the resolver's single match stands.
            index = (_named_index(link, indexes.by_identity) if link.markdown_relative
                     else candidates[0].path if len(candidates) == 1 else None)
            if index is None or not indexes.verified(index):
                pages[path]["missing"] += 1
        pages[path]["links"] = sorted(links)
    # Detect additions, removals and changed source bytes before publishing.
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
    for path, digest in hashes:
        _, current = retrieval_reads.read_snapshot(vault, path, budget=budget)
        if current != digest:
            raise ValueError("wiki changed during maintenance scan")
    if indexes:
        indexes.recheck()
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
    return pages, hashes


def report(vault, *, page=None, scope=None, kind=None, severity=None, limit=10, offset=0, expected_snapshot=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if type(offset) is not int or not 0 <= offset <= MAX_FINDINGS:
        raise ValueError("invalid offset")
    if page is not None:
        retrieval_reads._canonical_page(page)
        if len(page) > wiki_catalog.MAX_PATH_CHARS or not retrieval_filters.canonical_wiki_prefix(page):
            raise ValueError("invalid page")
    if scope is not None and (len(scope) > wiki_catalog.MAX_PATH_CHARS or not retrieval_filters.canonical_wiki_prefix(scope)):
        raise ValueError("invalid scope")
    if kind is not None and kind not in TYPES:
        raise ValueError("invalid type")
    if severity is not None and severity not in ("info", "warning"):
        raise ValueError("invalid severity")
    if expected_snapshot is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_snapshot):
        raise ValueError("invalid snapshot")
    if offset and expected_snapshot is None:
        raise ValueError("continuation requires expected snapshot")
    pages, hashes = scan(vault, include_links=kind in (None, "hub"))
    findings = []
    for module, expected_type in zip(MODULES, TYPES):
        for item in module.findings(pages):
            if (not isinstance(item, dict) or set(item) != {"page", "type", "severity", "code", "message"}
                    or item["page"] not in pages or item["type"] != expected_type
                    or item["severity"] not in ("info", "warning")
                    or not isinstance(item["code"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", item["code"])
                    or not isinstance(item["message"], str) or len(item["message"]) > MAX_MESSAGE):
                raise ValueError("invalid maintenance finding")
            # An excluded page's own findings appear only when --page names a page that is not withdrawn.
            if page_identity.hidden(pages[item["page"]]) and not (
                    item["page"] == page and pages[page]["policy"] == "no-search"):
                continue
            findings.append(item)
            if len(findings) > MAX_FINDINGS:
                raise ValueError("maintenance findings limit exceeded")
    findings.sort(key=lambda f: (f["page"], f["type"], f["severity"], f["code"], f["message"]))
    filters = {"page": page, "scope": scope, "type": kind, "severity": severity}
    snapshot = hashlib.sha256(json.dumps([1, str(vault.resolve()), hashes, filters, findings], ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    if expected_snapshot is not None and snapshot != expected_snapshot:
        raise ValueError("stale continuation; run the report again")
    selected = [f for f in findings if (page is None or f["page"] == page)
                and (scope is None or f["page"].startswith(scope + "/"))
                and (kind is None or f["type"] == kind) and (severity is None or f["severity"] == severity)]
    if offset > len(selected):
        raise ValueError("invalid offset")
    end = min(offset + limit, len(selected))
    return {"operation": "maintenance", "findings": selected[offset:end], "total": len(selected), "snapshot": snapshot,
            "continuation": {"offset": end, "expectedSnapshot": snapshot} if end < len(selected) else None}


def main(argv, *, config_path, resolve_vault, load_config):
    parser = argparse.ArgumentParser(prog="obsidian-second-brain maintenance", description=__doc__)
    parser.add_argument("--vault")
    parser.add_argument("--config")
    parser.add_argument("--page")
    parser.add_argument("--scope")
    parser.add_argument("--type", choices=TYPES)
    parser.add_argument("--severity", choices=("info", "warning"))
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--expected-snapshot")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        config, error = load_config(config_path(args.config))
        if error:
            raise ValueError("invalid selected integration config: " + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ValueError("no vault selected; pass --vault")
        output = report(vault, page=args.page, scope=args.scope, kind=args.type, severity=args.severity,
                        limit=args.limit, offset=args.offset, expected_snapshot=args.expected_snapshot)
        if args.json:
            print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        else:
            for finding in output["findings"]:
                print(f"{finding['page']}: {finding['severity']} {finding['type']}/{finding['code']}: {finding['message']}")
            print(f"{output['total']} finding(s); snapshot {output['snapshot']}")
            if output["continuation"]:
                print(f"Continue with --offset {output['continuation']['offset']} --expected-snapshot {output['snapshot']}")
        return 0
    except (ValueError, OSError, UnicodeError, RecursionError) as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"obsidian-second-brain: {exc}", file=sys.stderr)
        return 1
