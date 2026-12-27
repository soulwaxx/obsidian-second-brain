"""Bounded reverse traversal of explicitly declared page dependencies."""
from __future__ import annotations

from collections import defaultdict, deque
import re

import evidence_dependencies
import evidence_ledger
import page_identity

MAX_PAGES = 1000
MAX_EDGES = 10000
MAX_LIMIT = 100
MAX_DEPTH = 10
_HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def impact(pages, hashes, *, page=None, page_id=None, source=None, limit=50, depth=5):
    """Return possible downstream review candidates from one explicitly changed seed.

    Inputs are a maintenance scan and its path-to-raw-hex hash mapping. The
    caller acquires and validates the snapshot; this function performs no I/O.
    """
    if not isinstance(pages, dict) or not isinstance(hashes, dict):
        raise ValueError("pages and hashes must be dictionaries")
    if sum(value is not None for value in (page, page_id, source)) != 1:
        raise ValueError("select exactly one of page, page_id or source")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError("limit must be between 1 and 100")
    if type(depth) is not int or not 1 <= depth <= MAX_DEPTH:
        raise ValueError("depth must be between 1 and 10")
    if len(pages) > MAX_PAGES:
        raise ValueError("impact page limit exceeded")
    for path, entry in pages.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("meta"), dict):
            raise ValueError("invalid scanned page")
        if not isinstance(hashes.get(path), str) or not _HASH.fullmatch(hashes[path]):
            raise ValueError("missing or invalid page hash")
    index = page_identity.IdentityIndex(pages)
    if source is not None:
        if not isinstance(source, str) or not evidence_ledger._SOURCE_ID.fullmatch(source):
            raise ValueError("invalid source ID")
        seed = {"source": source}
        seed_path = None
        initial = [("source", source)]
    else:
        seed_path = index.resolve(page=page, page_id=page_id)
        page_identity.require_readable(pages, seed_path)
        seed = {"page": page, "pageId": page_id, "resolvedPage": seed_path,
                "status": "resolved" if seed_path else "missing"}
        initial = [("id", page_id)] if page_id is not None else [("path", page)]
        if seed_path is not None:
            identity = pages[seed_path]["meta"].get("x-page-id")
            initial = [("path", seed_path)]
            if page_identity.valid_id(identity):
                initial.append(("id", identity))

    reverse = defaultdict(list)
    count = 0
    policy_omitted = False
    for dependent in sorted(pages):
        # An excluded dependent is never named, neither as an item nor by a refusal.
        excluded = dependent != seed_path and page_identity.hidden(pages[dependent])
        try:
            declared_dependencies = evidence_dependencies.dependencies(pages[dependent]["meta"])
        except ValueError as exc:
            if excluded:
                policy_omitted = True
                continue
            raise ValueError(f"{dependent}: {exc}") from exc
        for dep in declared_dependencies:
            count += 1
            if count > MAX_EDGES:
                raise ValueError("impact dependency limit exceeded")
            if "source" in dep:
                key = ("source", dep["source"])
                edge = {"source": dep["source"]}
            else:
                declared = dep["page"]
                identity = dep.get("pageId")
                try:
                    resolved = index.resolve(page=declared, page_id=identity)
                except ValueError as exc:
                    if excluded:
                        policy_omitted = True
                        continue
                    target = declared if identity is None else f"{declared} (pageId {identity})"
                    raise ValueError(f"{dependent}: dependency {target}: {exc}") from exc
                key = ("id", identity) if identity is not None else ("path", declared)
                expected = dep.get("hash")
                current = hashes.get(resolved) if resolved is not None else None
                status = ("not-recorded" if expected is None else "unavailable" if current is None
                          else "matches" if expected == current else "changed")
                edge = {"page": declared, "pageId": identity, "resolvedPage": resolved,
                        "resolution": "missing" if resolved is None else "moved" if resolved != declared else "resolved",
                        "recordedHash": expected, "currentHash": current, "hashStatus": status}
                if identity is not None and resolved is None:
                    # The ID is gone (page deleted, or ID removed). Keep the
                    # declared path reachable unless another identified page
                    # has taken it over.
                    current_id = pages[declared]["meta"].get("x-page-id") if declared in pages else None
                    if not page_identity.valid_id(current_id):
                        reverse[("path", declared)].append((dependent, edge))
            reverse[key].append((dependent, edge))

    # BFS discovers the shortest path. Sorting keys and dependents fixes which
    # edge is shown when a candidate has multiple equally short paths.
    queue = deque((key, 0) for key in sorted(initial))
    seen_keys = set(initial)
    seen_pages = {seed_path} if seed_path is not None else set()
    results = []
    depth_truncated = False
    while queue:
        key, distance = queue.popleft()
        for dependent, edge in reverse.get(key, ()):
            if dependent in seen_pages:
                continue
            if page_identity.hidden(pages[dependent]):
                # Not expanded either: a path through it would disclose its declaration.
                policy_omitted = True
                continue
            if distance >= depth:
                depth_truncated = True
                continue
            seen_pages.add(dependent)
            results.append({"page": dependent, "distance": distance + 1, "via": edge})
            keys = [("path", dependent)]
            identity = pages[dependent]["meta"].get("x-page-id")
            if page_identity.valid_id(identity):
                # An edge naming an ambiguous ID was already refused above.
                keys.append(("id", identity))
            for next_key in sorted(keys):
                if next_key not in seen_keys:
                    seen_keys.add(next_key)
                    queue.append((next_key, distance + 1))
    return {"impact": "okf-evidence-impact-v1", "seed": seed,
            "scope": "Declared dependencies suggest review candidates, not invalidity or factual conclusions.",
            "limit": limit, "depth": depth, "items": results[:limit],
            "truncated": len(results) > limit or depth_truncated or policy_omitted,
            "limitTruncated": len(results) > limit, "depthTruncated": depth_truncated,
            **({"policyOmitted": True} if policy_omitted else {})}
