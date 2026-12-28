"""List pages whose explicitly declared evidence premises should be reviewed."""
from __future__ import annotations

import re

import evidence_dependencies
import evidence_impact
import evidence_ledger
import page_identity

MAX_STATUS = 1024
_HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
STATES = ("matches", "changed", "not-recorded", "moved", "missing", "deprecated", "superseded",
          "ledger-source-current", "ledger-source-stale", "ledger-source-currentness-unknown",
          "missing-source-record", "invalid-source-identity")
# "withdrawn" and "no-search" are counted in totals only when a premise has them.
REVIEW_STATES = frozenset({"changed", "missing", "deprecated", "superseded", "ledger-source-stale",
                           "missing-source-record", "invalid-source-identity", "withdrawn"})
_FRESHNESS = {"current": "ledger-source-current", "stale": "ledger-source-stale",
              "unknown": "ledger-source-currentness-unknown"}
SCOPE = ("Declared premises only; a listed page is a candidate for review, not a finding about its content. "
         "A matching hash shows unchanged bytes and does not prove support. Updating a recorded hash is a "
         "human decision made after review, through the normal reviewed write workflow.")


def _page_premise(index, pages, hashes, dep):
    declared, identity = dep["page"], dep.get("pageId")
    resolved = index.resolve(page=declared, page_id=identity)
    if (resolved is None and identity is not None and declared in pages and page_identity.hidden(pages[declared])
            and not page_identity.valid_id(pages[declared]["meta"].get("x-page-id"))):
        resolved = declared  # An excluded page's unreadable ID must not turn it into a "missing" one.
    if resolved is not None and page_identity.hidden(pages[resolved]):
        # Only the declared strings and the policy: nothing is read from the excluded page.
        policy = pages[resolved]["policy"]
        return {"page": declared, "pageId": identity, "resolvedPage": None, "resolution": policy,
                "recordedHash": dep.get("hash"), "currentHash": None, "hashStatus": "unavailable",
                "states": [policy]}
    # Same hash and resolution rules as the edges of evidence_impact.impact.
    recorded = dep.get("hash")
    current = hashes.get(resolved) if resolved is not None else None
    status = ("not-recorded" if recorded is None else "unavailable" if current is None
              else "matches" if recorded == current else "changed")
    resolution = "missing" if resolved is None else "moved" if resolved != declared else "resolved"
    states = [] if resolution == "resolved" else [resolution]
    if status != "unavailable":
        states.append(status)
    if resolved is not None:
        meta = pages[resolved]["meta"]
        if meta.get("status") == "deprecated":
            states.append("deprecated")
        if meta.get("superseded_by") not in (None, ""):
            states.append("superseded")
    return {"page": declared, "pageId": identity, "resolvedPage": resolved, "resolution": resolution,
            "recordedHash": recorded, "currentHash": current, "hashStatus": status, "states": states}


def page_states(pages, hashes, page, recorded):
    """States of one path-only premise, for callers holding their own snapshot of that page."""
    return _page_premise(page_identity.IdentityIndex(pages), pages, hashes, {"page": page, "hash": recorded})["states"]


def _source_premise(records, source):
    record = records.get(source)
    if record is None:
        return {"source": source, "freshness": None, "states": ["missing-source-record"]}
    valid = evidence_ledger.source_identity(record["locator"], record["contentHash"]) == source
    return {"source": source, "freshness": record["freshness"],
            "states": [_FRESHNESS[record["freshness"]] if valid else "invalid-source-identity"]}


def premises(records, pages, hashes, *, page=None, page_id=None, limit=50):
    """Compare every declared premise with the supplied snapshots; never edit anything.

    ``records`` is a validated ledger snapshot keyed by record ID; ``pages`` and
    ``hashes`` come from ``maintenance.scan(strict_metadata=True)``. The caller
    acquires and rechecks the snapshots; this function performs no I/O.
    """
    if not all(isinstance(value, dict) for value in (records, pages, hashes)):
        raise ValueError("records, pages and hashes must be dictionaries")
    if page is not None and page_id is not None:
        raise ValueError("select at most one of page or page_id")
    if type(limit) is not int or not 1 <= limit <= evidence_impact.MAX_LIMIT:
        raise ValueError("limit must be between 1 and 100")
    if len(pages) > evidence_impact.MAX_PAGES:
        raise ValueError("premises page limit exceeded")
    for path, entry in pages.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("meta"), dict):
            raise ValueError("invalid scanned page")
        if not isinstance(hashes.get(path), str) or not _HASH.fullmatch(hashes[path]):
            raise ValueError("missing or invalid page hash")
    index = page_identity.IdentityIndex(pages)
    selected = None
    if page is not None or page_id is not None:
        selected = index.resolve(page=page, page_id=page_id)
        if selected is None:
            raise ValueError("page not found")
        page_identity.require_readable(pages, selected)

    declared_by_page = {}
    totals = dict.fromkeys(STATES, 0)
    listed = set()
    count = 0
    policy_omitted = False
    for path in sorted(pages):
        excluded = path != selected and page_identity.hidden(pages[path])
        try:
            dependencies = evidence_dependencies.dependencies(pages[path]["meta"])
        except ValueError as exc:
            if excluded:
                policy_omitted = True
                continue
            raise ValueError(f"{path}: {exc}") from exc
        if excluded:
            policy_omitted = policy_omitted or bool(dependencies)
            continue
        count += len(dependencies)
        if count > evidence_impact.MAX_EDGES:
            raise ValueError("premises dependency limit exceeded")
        rows = []
        for dep in dependencies:
            if "source" in dep:
                row = _source_premise(records, dep["source"])
            else:
                try:
                    row = _page_premise(index, pages, hashes, dep)
                except ValueError as exc:
                    identity = dep.get("pageId")
                    target = dep["page"] if identity is None else f"{dep['page']} (pageId {identity})"
                    raise ValueError(f"{path}: dependency {target}: {exc}") from exc
            for state in row["states"]:
                totals[state] = totals.get(state, 0) + 1
            if not REVIEW_STATES.isdisjoint(row["states"]):
                listed.add(path)
            rows.append(row)
        if rows:
            declared_by_page[path] = rows

    shown = sorted(listed) if selected is None else [selected]
    items = []
    for path in shown[:limit]:
        rows = declared_by_page.get(path, [])
        reasons, others = [], []
        for row in rows:
            (others if REVIEW_STATES.isdisjoint(row["states"]) else reasons).append(row)
        status = pages[path]["meta"].get("status")
        item = {"page": path, "status": status if isinstance(status, str) and len(status) <= MAX_STATUS else None,
                "contentHash": hashes[path], "reviewNeeded": path in listed, "premiseCount": len(rows),
                "notRecorded": sum("not-recorded" in row["states"] for row in rows), "reasons": reasons,
                # One hop, kept apart from the direct reasons; evidence impact covers transitivity.
                "premisesOnReviewList": sorted({row["resolvedPage"] for row in rows
                                                if row.get("resolvedPage") in listed
                                                and row["resolvedPage"] != path})}
        if selected is not None:
            item["otherPremises"] = others
        items.append(item)
    return {"premises": "okf-evidence-premises-v1", "scope": SCOPE, "selected": selected,
            "totals": {"pages": len(declared_by_page), "reviewPages": len(listed), "premises": count,
                       "states": totals},
            "limit": limit, "items": items, "truncated": len(shown) > limit,
            **({"policyOmitted": True} if policy_omitted else {})}
