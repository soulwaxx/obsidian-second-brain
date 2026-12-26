"""Read-only, bounded wiki maintenance findings."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

import maintenance_consolidation
import maintenance_hubs
import maintenance_relationships
import retrieval_filters
import retrieval_reads
import wiki_catalog
from module_loading import load_source

LINT = load_source("maintenance_lint", str(Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw/lint.py"))
MAX_PAGES = 1000
MAX_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_FINDINGS = 10000
MAX_MESSAGE = 1000
MODULES = (maintenance_consolidation, maintenance_hubs, maintenance_relationships)
TYPES = ("consolidation", "hub", "relationship")


class Budget:
    def __init__(self):
        self.bytes_left = MAX_BYTES
        self.entries = 0

    def entry(self):
        self.entries += 1
        if self.entries > 2000000:
            raise ValueError("maintenance scan entry limit exceeded")

    def file_size(self, size):
        if size > MAX_FILE_BYTES or size > self.bytes_left:
            raise ValueError("maintenance source size limit exceeded")

    def consume(self, size):
        self.bytes_left -= size


def scan(vault):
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
        text = raw.decode("utf-8-sig")
        fm = LINT._parse_frontmatter(text)
        meta, error = validator._parse_frontmatter_yaml(text)
        if error or not isinstance(meta, dict):
            meta = {}
        masked = LINT._mask_markdown_code(text, fm.end_offset)
        parsed[path] = LINT._Page(path, vault / path, text, masked, fm, frozenset(), frozenset(), True)
        pages[path] = {"text": text, "body": text[fm.end_offset:], "meta": meta, "links": [], "missing": 0}
        hashes.append((path, digest))
    targets = [LINT._Target(path, vault / path, parsed[path]) for path in paths]
    resolver = LINT._Resolver(targets, "wiki")
    for path in paths:
        links = set()
        for link in LINT._parse_links(parsed[path]):
            candidates = resolver.resolve(link)
            if len(candidates) == 1:
                links.add(candidates[0].path)
            else:
                pages[path]["missing"] += 1
        pages[path]["links"] = sorted(links)
    # Detect additions, removals and changed source bytes before publishing.
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
    for path, digest in hashes:
        _, current = retrieval_reads.read_snapshot(vault, path, budget=budget)
        if current != digest:
            raise ValueError("wiki changed during maintenance scan")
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
    pages, hashes = scan(vault)
    findings = []
    for module, expected_type in zip(MODULES, TYPES):
        for item in module.findings(pages):
            if (not isinstance(item, dict) or set(item) != {"page", "type", "severity", "code", "message"}
                    or item["page"] not in pages or item["type"] != expected_type
                    or item["severity"] not in ("info", "warning")
                    or not isinstance(item["code"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", item["code"])
                    or not isinstance(item["message"], str) or len(item["message"]) > MAX_MESSAGE):
                raise ValueError("invalid maintenance finding")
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
