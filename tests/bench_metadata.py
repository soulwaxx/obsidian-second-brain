#!/usr/bin/env python3
"""Isolated experiment, not a runtime cache. Run with python tests/bench_metadata.py."""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw"))
import lint


@dataclass(frozen=True)
class Document:
    digest: str
    stat: tuple[int, int, int, int, int]
    page: object
    links: tuple
    frontmatter: object
    status: object
    eligible: bool


def fingerprint(path):
    s = path.stat()
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def verified_bytes(path):
    before = fingerprint(path)
    data = path.read_bytes()
    after = fingerprint(path)
    if before != after:
        raise OSError("source changed while reading")
    return hashlib.sha256(data).hexdigest(), after


class MetadataPrototype:
    """In-memory metadata, scoped to one sequential experiment, never persisted."""
    def __init__(self):
        self.documents = {}
        self.hits = 0
        self.misses = 0

    def scan(self, root):
        original_page = lint._page_metadata
        original_links = lint._parse_links
        seen = set()
        by_page = {}

        def page_metadata(path, relative, prefix):
            key = (str(path), relative, prefix)
            seen.add(key)
            digest, stat = verified_bytes(path)  # Hash even when the stat matches.
            doc = self.documents.get(key)
            if doc is None or doc.digest != digest or doc.stat != stat:
                self.misses += 1
                page = original_page(path, relative, prefix)
                data, _ = lint._validator()._parse_frontmatter_yaml(page.text)
                links = tuple(original_links(page))
                # _page_metadata reads separately; reject a changing source rather
                # than attach parsed metadata to a different verified snapshot.
                if verified_bytes(path) != (digest, stat):
                    raise OSError("source changed while parsing")
                doc = Document(digest, stat, page, links, data,
                               data.get("status") if isinstance(data, dict) else None,
                               lint._orphan_candidate(page, prefix))
                self.documents[key] = doc
            else:
                self.hits += 1
            by_page[id(doc.page)] = doc
            return doc.page

        def parse_links(page):
            doc = by_page.get(id(page))
            return list(doc.links) if doc is not None else original_links(page)

        try:
            with patch.object(lint, "_page_metadata", page_metadata), patch.object(lint, "_parse_links", parse_links):
                return lint.lint_vault(root, as_of="2026-01-01")
        finally:
            self.documents = {key: doc for key, doc in self.documents.items() if key in seen}


def make_fixture(root, count):
    wiki = root / "wiki"
    wiki.mkdir()
    for i in range(count):
        (wiki / f"page-{i:04}.md").write_text(
            f"---\ntype: concept\nstatus: stable\naliases: [alias-{i}]\n---\n"
            f"# Heading {i}\n\nSynthetic content. [[page-{(i + 1) % count:04}#Heading {(i + 1) % count}]]\n",
            encoding="utf-8")


def run(count, repeats):
    with tempfile.TemporaryDirectory(prefix="metadata-bench-") as temp:
        root = Path(temp)
        make_fixture(root, count)
        cache = MetadataPrototype()
        # Cold prototype includes metadata construction; compare the complete report.
        start = time.perf_counter()
        cold = cache.scan(root)
        cold_seconds = time.perf_counter() - start
        if cold != lint.lint_vault(root, as_of="2026-01-01"):
            raise AssertionError("cold report parity failed")
        times = {"full": [], "shared": []}
        for iteration in range(repeats):
            # Alternate order to reduce systematic order bias.
            results = {}
            for name in (("full", "shared") if iteration % 2 == 0 else ("shared", "full")):
                start = time.perf_counter()
                results[name] = (lint.lint_vault(root, as_of="2026-01-01") if name == "full" else cache.scan(root))
                times[name].append(time.perf_counter() - start)
            if results["full"] != results["shared"]:
                raise AssertionError("full report parity failed")
        # One changed target, with unchanged inbound sources, forces cross-page resolution.
        target = root / "wiki" / "page-0000.md"
        target.write_text(target.read_text(encoding="utf-8").replace("# Heading 0", "# Changed 0"), encoding="utf-8")
        start = time.perf_counter()
        edited = cache.scan(root)
        edited_seconds = time.perf_counter() - start
        if edited != lint.lint_vault(root, as_of="2026-01-01"):
            raise AssertionError("edited report parity failed")
        return {"pages": count, "repeats": repeats, "cold_shared_seconds": cold_seconds,
                "one_edit_shared_seconds": edited_seconds, "seconds": times,
                "median_seconds": {k: statistics.median(v) for k, v in times.items()},
                "hits": cache.hits, "misses": cache.misses, "parity": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", type=int, default=300)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.pages < 1 or args.repeats < 1:
        parser.error("pages and repeats must be positive")
    print(json.dumps(run(args.pages, args.repeats), indent=2))


if __name__ == "__main__":
    main()
