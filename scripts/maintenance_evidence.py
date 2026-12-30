"""Advisory checks for declared page IDs and evidence dependencies; no I/O."""

from evidence_dependencies import dependencies
from page_identity import IdentityIndex, valid_id

MESSAGES = {
    "evidence-invalid-dependencies": "x-evidence-dependencies is invalid; evidence impact, neighbors and premises refuse every report until it is repaired.",
    "evidence-invalid-page-id": "x-page-id is invalid; evidence reports refuse this page until it is repaired.",
    "evidence-duplicate-page-id": "Another page declares the same x-page-id; evidence reports refuse the ID until it is unique.",
}


def findings(pages):
    """Yield at most one content-free advisory per issue code and page."""
    ids = IdentityIndex(pages).ids
    for page, data in sorted(pages.items()):
        meta, codes = data["meta"], []
        if "x-page-id" in meta:
            identity = meta["x-page-id"]
            if not valid_id(identity):
                codes.append("evidence-invalid-page-id")
            elif len(ids[identity]) > 1:
                codes.append("evidence-duplicate-page-id")
        try:
            dependencies(meta)
        except ValueError:
            codes.append("evidence-invalid-dependencies")
        for code in sorted(codes):
            yield {"page": page, "type": "evidence", "severity": "warning", "code": code, "message": MESSAGES[code]}
