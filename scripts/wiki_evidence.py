"""Bounded, read-only CLI entry point for evidence navigation."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

import evidence_ledger
import maintenance
import page_identity
from module_loading import load_source

_LIFECYCLE = load_source("wiki_evidence_lifecycle", str(Path(__file__).with_name("wiki_lifecycle.py")))
MAX_RECORDS = 1000
MAX_RECORD_BYTES = 256 * 1024
MAX_LEDGER_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024


class LedgerNameError(ValueError):
    """``unnamed`` leaves out the file name, which may be that of an excluded page."""
    unnamed = "unrecognized evidence ledger entry"


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in evidence ledger record")
        result[key] = value
    return result


def _ledger(vault):
    """Read an independently bounded snapshot; reject unsafe or changing inputs."""
    try:
        directory = _LIFECYCLE.secure_dir(vault / "wiki/meta/evidence", create=False)
    except FileNotFoundError:
        return {}, None
    try:
        before = os.fstat(directory)
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                names.append(entry.name)
                if len(names) > MAX_RECORDS:
                    raise ValueError("evidence ledger entry limit exceeded")
        records, fingerprints, total = {}, [], 0
        for name in sorted(names):
            if name == ".DS_Store":  # Finder metadata, never a record
                continue
            if not name.endswith(".json"):
                raise LedgerNameError(f"unrecognized evidence ledger entry: {name}")
            # Reject special files before opening them, then recheck the descriptor.
            listed = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(listed.st_mode):
                raise ValueError("unsafe or oversized evidence ledger record")
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_RECORD_BYTES:
                    raise ValueError("unsafe or oversized evidence ledger record")
                total += info.st_size
                if total > MAX_LEDGER_BYTES:
                    raise ValueError("evidence ledger size limit exceeded")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(MAX_RECORD_BYTES + 1)
                after = os.fstat(fd)
                if len(raw) != info.st_size or _fingerprint(info) != _fingerprint(after):
                    raise ValueError("evidence ledger changed during read")
                try:
                    record = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
                    evidence_ledger.validate_record(record, expected_id=name[:-5], check_source_identity=False)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid evidence ledger record {name}: {exc}") from exc
                records[record["id"]] = record
                fingerprints.append((name, hashlib.sha256(raw).hexdigest()))
            finally:
                os.close(fd)
        if _fingerprint(before) != _fingerprint(os.fstat(directory)):
            raise ValueError("evidence ledger changed during read")
        return records, fingerprints
    finally:
        os.close(directory)


def _module(name):
    return load_source("wiki_cli_" + name, str(Path(__file__).with_name(name + ".py")))


def main(argv, *, config_path, resolve_vault, load_config, visible_only=False):
    parser = argparse.ArgumentParser(prog="obsidian-second-brain evidence", description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    for name in ("identity", "impact", "trace", "explain", "neighbors", "premises"):
        p = sub.add_parser(name)
        p.add_argument("--vault")
        p.add_argument("--config")
        p.add_argument("--json", action="store_true")
        if name != "trace":
            p.add_argument("--page")
            p.add_argument("--page-id")
        if name == "impact":
            p.add_argument("--source")
            p.add_argument("--depth", type=int, default=5)
        if name == "neighbors":
            p.add_argument("--depth", type=int, default=1)
            p.add_argument("--direction", choices=("in", "out", "both"), default="both")
            p.add_argument("--kind", action="append", choices=("link", "dependency", "supersession", "evidence"))
        if name == "trace":
            p.add_argument("--claim", required=True)
        if name != "identity":
            p.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)
    try:
        config, error = load_config(config_path(args.config))
        if error:
            raise ValueError("invalid selected integration config: " + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ValueError("no vault selected; pass --vault")
        vault = Path(vault)
        if args.operation != "identity" and not 1 <= args.limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if args.operation == "impact" and not 1 <= args.depth <= 10:
            raise ValueError("depth must be between 1 and 10")
        if args.operation == "neighbors" and not 1 <= args.depth <= 3:
            raise ValueError("depth must be between 1 and 3")
        uses_ledger = args.operation not in {"identity", "impact"}
        records, snapshot = _ledger(vault) if uses_ledger else ({}, None)
        pages, pairs = maintenance.scan(vault, include_links=False, strict_metadata=True)
        hashes = dict(pairs)
        if args.operation == "identity":
            output = page_identity.identity(pages, hashes, page=args.page, page_id=args.page_id)
        elif args.operation == "impact":
            output = _module("evidence_impact").impact(pages, hashes, page=args.page, page_id=args.page_id,
                                                       source=args.source, limit=args.limit, depth=args.depth)
        elif args.operation == "trace":
            output = _module("evidence_trace").trace(vault, records, claim=args.claim, limit=args.limit, pages=pages, hashes=hashes,
                                                     visible_only=visible_only)
        elif args.operation == "neighbors":
            output = _module("evidence_neighbors").neighbors(
                vault, records, pages, hashes, page=args.page, page_id=args.page_id, depth=args.depth,
                direction=args.direction, kinds=args.kind, limit=args.limit)
        elif args.operation == "premises":
            output = _module("evidence_premises").premises(records, pages, hashes, page=args.page,
                                                           page_id=args.page_id, limit=args.limit)
        else:
            page = page_identity.IdentityIndex(pages).resolve(page=args.page, page_id=args.page_id)
            if page is None:
                raise ValueError("page not found")
            output = _module("evidence_explain").explain(vault, records, pages, hashes, page=page, limit=args.limit)
        if uses_ledger and _ledger(vault)[1] != snapshot:
            raise ValueError("evidence ledger changed during report")
        rendered = json.dumps(output, ensure_ascii=False, sort_keys=True)
        if len(rendered.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise ValueError("evidence output limit exceeded")
        print(rendered)
        return 0
    except (ValueError, OSError, UnicodeError, RecursionError) as exc:
        if args.json:
            message = exc.unnamed if visible_only and isinstance(exc, LedgerNameError) else str(exc)
            print(json.dumps({"error": message}, ensure_ascii=False))
        else:
            print(f"obsidian-second-brain: {exc}", file=sys.stderr)
        return 1
