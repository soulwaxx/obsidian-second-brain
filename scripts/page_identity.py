"""Optional, read-only page identity lookup over a maintenance scan."""
from __future__ import annotations

import re

import retrieval_filters
import retrieval_reads
import wiki_catalog

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_HASH = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
# Scanned pages that reports must not name unless the user selected them.
HIDDEN_POLICIES = ("no-search", "withdrawn")


def hidden(entry):
    """Whether a scanned page's retrieval policy makes it non-discoverable."""
    return entry.get("policy") in HIDDEN_POLICIES


def require_readable(pages, path):
    """Refuse a withdrawn page as the selected page of a report; the message carries nothing from it."""
    if path is not None and pages[path].get("policy") == "withdrawn":
        raise ValueError("page is withdrawn from retrieval by its x-osb-retrieval declaration")


def valid_id(value):
    """Whether value is a valid explicit x-page-id (absence is not an ID)."""
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _page_path(page):
    retrieval_reads._canonical_page(page)
    if len(page) > wiki_catalog.MAX_PATH_CHARS or not retrieval_filters.canonical_wiki_prefix(page):
        raise ValueError("invalid page")


class IdentityIndex:
    """Index current paths and explicit IDs; never derive identity from a name."""

    def __init__(self, pages):
        self.pages = pages
        self.ids = {}
        for path, entry in pages.items():
            meta = entry["meta"]
            if "x-page-id" in meta and valid_id(meta["x-page-id"]):
                self.ids.setdefault(meta["x-page-id"], []).append(path)

    def resolve(self, page=None, page_id=None):
        if page is None and page_id is None:
            raise ValueError("page or page_id is required")
        if page is not None:
            _page_path(page)
        if page_id is not None:
            if not valid_id(page_id):
                raise ValueError("invalid page ID")
            paths = self.ids.get(page_id, [])
            if len(paths) > 1:
                raise ValueError("ambiguous page ID")
            return paths[0] if paths else None
        if page not in self.pages:
            return None
        meta = self.pages[page]["meta"]
        if "x-page-id" in meta:
            identity = meta["x-page-id"]
            if not valid_id(identity):
                raise ValueError("invalid page ID")
            if len(self.ids[identity]) != 1:
                raise ValueError("ambiguous page ID")
        return page


def identity(pages, hashes, *, page=None, page_id=None):
    """Return JSON-ready current identity evidence, without accessing history."""
    index = IdentityIndex(pages)
    path = index.resolve(page=page, page_id=page_id)
    require_readable(pages, path)
    if path is None:
        return {"status": "missing", "page": None, "pageId": page_id, "contentHash": None}
    digest = hashes.get(path)
    if not isinstance(digest, str) or not _HASH.fullmatch(digest):
        raise ValueError("missing or invalid page hash")
    return {"status": "resolved", "page": path,
            "pageId": pages[path]["meta"].get("x-page-id"), "contentHash": digest}
