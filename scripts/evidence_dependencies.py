"""Parse explicitly declared evidence dependencies, not navigation links."""
from __future__ import annotations

import re

from evidence_ledger import _source_ids
from page_identity import _page_path, valid_id
from wiki_catalog import MAX_DEPTH

MAX_DEPENDENCIES = 100
_HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def dependencies(meta):
    """Return validated dependency mappings in declaration order.

    This checks syntax only, not whether a target exists or its identity/hash
    matches. Any invalid declaration raises a generic ValueError.
    """
    if not isinstance(meta, dict):
        raise ValueError("invalid evidence dependencies")
    items = meta.get("x-evidence-dependencies", [])
    if not isinstance(items, list) or len(items) > MAX_DEPENDENCIES:
        raise ValueError("invalid evidence dependencies")
    result = []
    pages, ids, sources = set(), set(), set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid evidence dependencies")
        keys = set(item)
        if keys == {"source"}:
            source = item["source"]
            try:
                _source_ids([source], "source")
            except ValueError:
                raise ValueError("invalid evidence dependencies") from None
            if source in sources:
                raise ValueError("invalid evidence dependencies")
            sources.add(source)
        elif "page" in keys and keys <= {"page", "pageId", "hash"}:
            page = item["page"]
            try:
                _page_path(page)
            except ValueError:
                raise ValueError("invalid evidence dependencies") from None
            if len(page.split("/")) > MAX_DEPTH + 1 or page in pages:
                raise ValueError("invalid evidence dependencies")
            pages.add(page)
            if "pageId" in item:
                identity = item["pageId"]
                if not valid_id(identity) or identity in ids:
                    raise ValueError("invalid evidence dependencies")
                ids.add(identity)
            if "hash" in item:
                digest = item["hash"]
                if not isinstance(digest, str) or not _HASH.fullmatch(digest):
                    raise ValueError("invalid evidence dependencies")
        else:
            raise ValueError("invalid evidence dependencies")
        result.append(dict(item))
    return result
