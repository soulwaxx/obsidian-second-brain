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
    status_warning: object
    frontmatter_error: object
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
    return data, after


def parse_page(data, path, relative, prefix):
    # Match Path.read_text(encoding="utf-8-sig") including universal newlines,
    # but parse the very bytes that were hashed, never a second file read.
    text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    frontmatter = lint._parse_frontmatter(text)
    masked = lint._mask_markdown_code(text, frontmatter.end_offset)
    headings = set()
    hierarchy = []
    for match in lint._ATX_HEADING_RE.finditer(masked):
        level = len(match.group(1))
        name = lint._normalize_heading(match.group(2))
        if not name:
            continue
        while hierarchy and hierarchy[-1][0] >= level:
            hierarchy.pop()
        hierarchy.append((level, name))
        headings.add((name,))
        for start in range(len(hierarchy)):
            headings.add(tuple(item[1] for item in hierarchy[start:]))
    blocks = frozenset(match.group(1).casefold() for match in lint._BLOCK_ID_RE.finditer(masked))
    return lint._Page(relative, path, text, masked, frontmatter, frozenset(headings),
                      blocks, relative == prefix or relative.startswith(f"{prefix}/"))


class MetadataPrototype:
    """In-memory metadata, scoped to one sequential experiment, never persisted."""
    def __init__(self):
        self.documents = {}
        self.hits = 0
        self.misses = 0

    def scan(self, root):
        original_links = lint._parse_links
        validator = lint._validator()
        original_yaml = validator._parse_frontmatter_yaml
        original_status = lint._status_outside_vocabulary
        original_eligible = lint._orphan_candidate
        seen = set()
        by_page = {}
        by_text = {}
        by_data = {}

        def page_metadata(path, relative, prefix):
            key = (str(path), relative, prefix)
            seen.add(key)
            data_bytes, stat = verified_bytes(path)
            digest = hashlib.sha256(data_bytes).hexdigest()  # Even when stat matches.
            doc = self.documents.get(key)
            if doc is None or doc.digest != digest or doc.stat != stat:
                self.misses += 1
                page = parse_page(data_bytes, path, relative, prefix)
                data, error = original_yaml(page.text)
                links = tuple(original_links(page))
                status = data.get("status") if isinstance(data, dict) else None
                warning = original_status(data) if isinstance(data, dict) else None
                doc = Document(digest, stat, page, links, data, status, warning,
                               error, original_eligible(page, prefix))
                self.documents[key] = doc
            else:
                self.hits += 1
            by_page[id(doc.page)] = doc
            by_text[id(doc.page.text)] = doc
            if isinstance(doc.frontmatter, dict):
                by_data[id(doc.frontmatter)] = doc
            return doc.page

        def parse_links(page):
            doc = by_page.get(id(page))
            return list(doc.links) if doc is not None else original_links(page)

        def parse_yaml(text):
            doc = by_text.get(id(text))
            if doc is not None and doc.page.text is text:
                return doc.frontmatter, doc.frontmatter_error
            return original_yaml(text)

        def status_warning(data):
            doc = by_data.get(id(data))
            return doc.status_warning if doc is not None and doc.frontmatter is data else original_status(data)

        def orphan_candidate(page, prefix):
            doc = by_page.get(id(page))
            if doc is not None and doc.page is page:
                return doc.eligible
            return original_eligible(page, prefix)

        try:
            with (patch.object(lint, "_page_metadata", page_metadata),
                  patch.object(lint, "_parse_links", parse_links),
                  patch.object(validator, "_parse_frontmatter_yaml", parse_yaml),
                  patch.object(lint, "_status_outside_vocabulary", status_warning),
                  patch.object(lint, "_orphan_candidate", orphan_candidate)):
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
