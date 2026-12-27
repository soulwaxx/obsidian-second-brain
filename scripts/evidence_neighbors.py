"""Bounded, read-only neighbors of one page. Proximity is not support or truth."""
from __future__ import annotations

from collections import Counter, defaultdict
import dataclasses
import json
from pathlib import Path
import posixpath
import re

import evidence_dependencies
import evidence_ledger
import maintenance
import maintenance_consolidation
import obsidian_compat
import page_identity
import review_outdated
import review_pairs

KINDS = ("link", "dependency", "supersession", "evidence")
DIRECTIONS = ("in", "out", "both")
MAX_PAGES = 1000
MAX_RECORDS = 10000
MAX_EDGES = 50000  # declared page edges plus ledger memberships
MAX_LIMIT = 100
MAX_DEPTH = 3
MAX_GROUP = 64  # pages sharing one record, or adjacent to one non-seed page
MAX_NEIGHBOR_EDGES = 20
MAX_SKIPPED = 100
MAX_STATUS = 100
MAX_RESULT_BYTES = 512 * 1024
_HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


class _Graph:
    def __init__(self):
        self.edges = 0
        self.declared = defaultdict(set)  # page -> {(kind, target, detail)}
        self.groups = defaultdict(set)  # page -> {record ID}
        self.members = defaultdict(dict)  # record ID -> {page: {reconciliation ID}}
        self.unresolved = defaultdict(Counter)  # page -> {(kind, reason): count}

    def _count(self):
        self.edges += 1
        if self.edges > MAX_EDGES:
            raise ValueError("neighbors edge limit exceeded")

    def declare(self, source, kind, target, detail=()):
        edge = (kind, target, detail)
        if source != target and edge not in self.declared[source]:
            self._count()
            self.declared[source].add(edge)

    def miss(self, page, kind, reason="missing"):
        self.unresolved[page][kind, reason] += 1

    def join(self, records, identity, kind, page, reconciliation=None):
        """Put ``page`` in the group of one existing ledger record."""
        record = records.get(identity) if isinstance(identity, str) else None
        if not isinstance(record, dict) or record.get("kind") != kind:
            self.miss(page, "evidence")
            return None
        if page not in self.members[identity]:
            self._count()
            self.members[identity][page] = set()
            self.groups[page].add(identity)
        if reconciliation:
            self.members[identity][page].add(reconciliation)
        return record


def _links(vault, pages, graph):
    """Resolve every page's authored links the way review_pairs.pairs does, without reading."""
    lint = maintenance.LINT
    parsed = {}
    work = 0
    for path in sorted(pages):
        entry = pages[path]
        text = entry["text"]
        work += review_pairs._link_scan_work(text)
        if work > review_pairs.MAX_LINK_WORK:
            raise ValueError("neighbors link scan work limit exceeded; select kinds without link")
        try:
            frontmatter = lint._parse_frontmatter(text)
        except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
            if not page_identity.hidden(entry):
                raise
            frontmatter = lint._Frontmatter(False, frozenset(), (), 0)
            text = ""  # An excluded page that cannot be parsed stays a link target by path only.
        if not frontmatter.aliases:
            aliases = []
            for key in ("alias", "aliases"):
                value = entry["meta"].get(key)
                if isinstance(value, str):
                    aliases.append(value)
                elif isinstance(value, list):
                    aliases.extend(item for item in value if isinstance(item, str))
            frontmatter = dataclasses.replace(frontmatter, aliases=tuple(sorted(set(aliases))))
        end = frontmatter.end_offset
        masked = ("".join(c if c in "\r\n" else " " for c in text[:end])
                  + maintenance_consolidation.mask_examples(text[end:]))
        parsed[path] = lint._Page(path, vault / path, text, masked, frontmatter, frozenset(), frozenset(), True)
    resolver = lint._Resolver([lint._Target(path, vault / path, page) for path, page in parsed.items()], "wiki")
    for path, page in parsed.items():
        authored, _ = obsidian_compat._authored_links(page)
        for item in authored:
            link = item["resolver_link"]
            if link.markdown_relative and link.file_part.startswith(("./", "../")):
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), link.file_part))
                targets = resolver._exact(relative) if relative.startswith("wiki/") else []
            else:
                targets = resolver.resolve(link)
            if len(targets) == 1:
                graph.declare(path, "link", targets[0].path)
            else:
                graph.miss(path, "link", "ambiguous" if targets else "missing")


def _dependencies(pages, records, graph, kinds):
    """Page dependencies (evidence_impact's ID and missing rules) and source dependencies."""
    index = page_identity.IdentityIndex(pages)
    for path in sorted(pages):
        try:
            declared_dependencies = evidence_dependencies.dependencies(pages[path]["meta"])
        except ValueError as exc:
            if page_identity.hidden(pages[path]):
                continue  # Never named by a refusal.
            raise ValueError(f"{path}: {exc}") from exc
        for dep in declared_dependencies:
            if "source" in dep:
                if "evidence" in kinds:
                    graph.join(records, dep["source"], "source", path)
                continue
            if "dependency" not in kinds:
                continue
            declared, identity = dep["page"], dep.get("pageId")
            try:
                target = index.resolve(page=declared, page_id=identity)
            except ValueError:
                graph.miss(path, "dependency", "ambiguous")
                continue
            resolution = "missing" if target is None else "moved" if target != declared else "resolved"
            # As in impact: a vanished ID keeps the declared path, unless
            # another identified page has taken that path over.
            if (target is None and identity is not None and declared in pages
                    and not page_identity.valid_id(pages[declared]["meta"].get("x-page-id"))):
                target = declared
            if target is None:
                graph.miss(path, "dependency")
            else:
                graph.declare(path, "dependency", target, (resolution,))


def _supersession(pages, graph):
    for path in sorted(pages):
        meta = pages[path]["meta"]
        if meta.get("superseded_by") in (None, ""):
            continue
        target = review_outdated.successor({"page": path, "metadata": meta})
        if target in pages:
            graph.declare(path, "supersession", target)
        else:
            graph.miss(path, "supersession")


def _evidence(pages, records, graph):
    """Group pages by the ledger claims, sources and assets they record."""
    for path in sorted(pages):
        meta = pages[path]["meta"]
        claims = meta.get("claims")
        if isinstance(claims, list):
            for identity in claims:
                claim = graph.join(records, identity, "claim", path)
                if claim:
                    for source in claim["support"] + claim["contradictions"]:
                        graph.join(records, source, "source", path)
        elif claims is not None:
            graph.miss(path, "evidence")
        sources = meta.get("sources")
        for entry in sources if isinstance(sources, list) else ():
            identity = entry.get("id") if isinstance(entry, dict) else None
            # Other IDs are page-local citation labels, not ledger references.
            if isinstance(identity, str) and evidence_ledger._SOURCE_ID.fullmatch(identity):
                graph.join(records, identity, "source", path)
    for record in records.values():
        if record.get("kind") == "baseline" and record["page"] in pages:
            latest = record["history"][-1]
            graph.join(records, latest["sourceId"], "source", record["page"], record["id"])
            graph.join(records, record["assetId"], "asset", record["page"], record["id"])


def neighbors(vault: Path, records: dict, pages: dict, hashes: dict, *, page: str | None = None,
              page_id: str | None = None, depth: int = 1, direction: str = "both",
              kinds=None, limit: int = 50) -> dict:
    """List pages near one seed in the supplied snapshots; performs no I/O.

    ``records`` is a validated ledger snapshot keyed by record ID. ``pages`` and
    ``hashes`` are maintenance.scan(strict_metadata=True)'s page mapping and
    path-to-raw-hex hashes (as a dict) for the same vault.
    """
    if not isinstance(vault, Path) or not all(isinstance(value, dict) for value in (records, pages, hashes)):
        raise ValueError("vault must be a Path and records, pages and hashes must be dicts")
    if (page is None) == (page_id is None):
        raise ValueError("select exactly one of page or page_id")
    if type(depth) is not int or not 1 <= depth <= MAX_DEPTH:
        raise ValueError("depth must be between 1 and 3")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError("limit must be between 1 and 100")
    if direction not in DIRECTIONS:
        raise ValueError("direction must be in, out or both")
    if kinds is None:
        kinds = KINDS
    elif (not isinstance(kinds, (list, tuple, set, frozenset)) or not kinds
            or any(kind not in KINDS for kind in kinds)):
        raise ValueError("kinds must be a non-empty selection of " + ", ".join(KINDS))
    kinds = tuple(kind for kind in KINDS if kind in kinds)
    if len(pages) > MAX_PAGES:
        raise ValueError("neighbors page limit exceeded")
    if len(records) > MAX_RECORDS:
        raise ValueError("neighbors ledger record limit exceeded")
    for path, entry in pages.items():
        if (not isinstance(entry, dict) or not isinstance(entry.get("meta"), dict)
                or not isinstance(entry.get("text"), str)):
            raise ValueError("invalid scanned page")
        if not isinstance(hashes.get(path), str) or not _HASH.fullmatch(hashes[path]):
            raise ValueError("missing or invalid page hash")
    seed = page_identity.IdentityIndex(pages).resolve(page=page, page_id=page_id)
    if seed is None:
        raise ValueError("page not found")
    page_identity.require_readable(pages, seed)
    # Excluded pages are never listed, expanded, counted or named; only the fact of an omission is.
    hidden = {path for path, entry in pages.items() if path != seed and page_identity.hidden(entry)}

    graph = _Graph()
    if "link" in kinds:
        _links(vault, pages, graph)
    if "dependency" in kinds or "evidence" in kinds:
        _dependencies(pages, records, graph, kinds)
    if "supersession" in kinds:
        _supersession(pages, graph)
    if "evidence" in kinds:
        _evidence(pages, records, graph)

    # Edges are (kind order, direction, via page, detail), so sorting is stable.
    directed = defaultdict(lambda: defaultdict(set))
    for source, declarations in graph.declared.items():
        for kind, target, detail in declarations:
            order = KINDS.index(kind)
            if direction != "in":
                directed[source][target].add((order, "out", source, detail))
            if direction != "out":
                directed[target][source].add((order, "in", target, detail))

    def adjacent(node):
        """Neighbors of one page, and the shared records too large to expand."""
        declared = directed.get(node, {})
        near = {other: set(edges) for other, edges in declared.items() if other not in hidden}
        omitted = len(near) < len(declared)
        oversized = {}
        for record in graph.groups.get(node, ()):
            members = graph.members[record]
            if hidden and not hidden.isdisjoint(members):
                omitted = True
                members = {other: found for other, found in members.items() if other not in hidden}
            if len(members) > MAX_GROUP:
                oversized["record", record] = len(members)
                continue
            for other, reconciliations in members.items():
                if other != node:
                    detail = (record, tuple(sorted(reconciliations | members[node])))
                    near.setdefault(other, set()).add((KINDS.index("evidence"), "undirected", node, detail))
        return near, oversized, omitted

    seen = {seed}
    policy_omitted = False
    frontier = [seed]
    reached = []
    skipped = {}
    unresolved = Counter()
    for distance in range(1, depth + 1):
        level = defaultdict(set)
        for node in frontier:
            near, oversized, omitted = adjacent(node)
            policy_omitted = policy_omitted or omitted
            skipped.update(oversized)
            if node != seed and len(near) > MAX_GROUP:
                skipped["page", node] = len(near)
                continue
            unresolved.update(graph.unresolved.get(node, {}))
            for other, edges in near.items():
                if other not in seen:
                    level[other] |= edges
        frontier = sorted(level)
        seen.update(frontier)
        reached.extend((distance, other, sorted(level[other])) for other in frontier)

    def reaches_further(node):
        near, oversized, _ = adjacent(node)
        return (any(other not in seen for other in near)
                or any(other not in seen and other not in hidden
                       for _, record in oversized for other in graph.members[record]))

    depth_truncated = any(reaches_further(node) for node in frontier)

    def describe(path):
        status = pages[path]["meta"].get("status")
        return {"page": path, "status": status[:MAX_STATUS] if isinstance(status, str) else None,
                "contentHash": hashes[path]}

    def render(edge):
        order, way, via, detail = edge
        item = {"kind": KINDS[order], "direction": way, "via": via}
        if item["kind"] == "dependency":
            item["resolution"] = detail[0]
        elif item["kind"] == "evidence":
            item["record"] = detail[0]
            if detail[1]:
                item["reconciliations"] = list(detail[1])
        return item

    items = [{**describe(path), "distance": distance,
              "edges": [render(edge) for edge in edges[:MAX_NEIGHBOR_EDGES]],
              "omittedEdges": max(0, len(edges) - MAX_NEIGHBOR_EDGES)}
             for distance, path, edges in reached[:limit]]
    limit_truncated = len(reached) > limit
    result = {
        "neighbors": "okf-evidence-neighbors-v1",
        "scope": "Links and recorded relationships show proximity only, not support, validity or truth.",
        "seed": {**describe(seed), "pageId": pages[seed]["meta"].get("x-page-id")},
        "depth": depth, "direction": direction, "kinds": list(kinds), "limit": limit,
        "items": items, "total": len(reached),
        "truncated": bool(limit_truncated or depth_truncated or skipped or policy_omitted
                          or any(item["omittedEdges"] for item in items)),
        "limitTruncated": limit_truncated, "depthTruncated": depth_truncated,
        "skippedGroups": [{kind: name, "pages": size}
                          for (kind, name), size in sorted(skipped.items())[:MAX_SKIPPED]],
        "skippedGroupCount": len(skipped),
        "unresolved": {kind: {reason: unresolved[kind, reason] for reason in ("missing", "ambiguous")}
                       for kind in kinds},
        **({"policyOmitted": True} if policy_omitted else {}),
    }
    if len(json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("neighbors output size limit exceeded")
    return result
