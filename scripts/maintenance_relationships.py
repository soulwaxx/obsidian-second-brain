"""Advisory checks for explicitly declared wiki relationships; no I/O."""

from page_identity import hidden
from retrieval_filters import canonical_wiki_prefix

# A None inverse denotes a deliberately one-way relationship.
INVERSES = {"broader": "narrower", "narrower": "broader", "related": "related", "references": None}

MESSAGES = {
    "relationship-invalid-metadata": "Use a list of relationship mappings with type and target.",
    "relationship-unknown-type": "Review the relationship type against the supported vocabulary.",
    "relationship-invalid-target": "Use an exact vault-relative wiki/...md target path.",
    "relationship-missing-target": "A declared relationship target is not in the supplied pages.",
    "relationship-missing-inverse": "A declared relationship lacks its explicit inverse on the target page.",
}


def _valid_path(value):
    return (isinstance(value, str) and value.startswith("wiki/")
            and value.casefold().endswith(".md") and canonical_wiki_prefix(value))


def findings(pages):
    """Yield at most one content-free advisory per issue code and page."""
    edges = set()
    issues = {}
    for page, data in pages.items():
        meta = data["meta"]
        if "x-osb-relationships" not in meta:
            continue
        records = meta["x-osb-relationships"]
        errors = issues.setdefault(page, set())
        if not isinstance(records, list):
            errors.add("relationship-invalid-metadata")
            continue
        for record in records:
            if not isinstance(record, dict) or set(record) != {"type", "target"}:
                errors.add("relationship-invalid-metadata")
                continue
            kind, target = record["type"], record["target"]
            if not isinstance(kind, str) or kind not in INVERSES:
                errors.add("relationship-unknown-type")
                continue
            if not _valid_path(target):
                errors.add("relationship-invalid-target")
                continue
            if target not in pages:
                errors.add("relationship-missing-target")
                continue
            edges.add((page, kind, target))

    for page, kind, target in edges:
        inverse = INVERSES[kind]
        # An excluded target's declarations are not reported on, so its inverse is not checked.
        if inverse is not None and not hidden(pages[target]) and (target, inverse, page) not in edges:
            issues[page].add("relationship-missing-inverse")

    for page in sorted(issues):
        for code in sorted(issues[page]):
            yield {"page": page, "type": "relationship", "severity": "warning",
                   "code": code, "message": MESSAGES[code]}
