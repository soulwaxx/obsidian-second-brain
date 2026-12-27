"""Bounded, read-only explanations of recorded evidence for one scanned page."""
from __future__ import annotations

import heapq
import os
from pathlib import Path
import re
from typing import Any

from module_loading import load_source
import maintenance
import page_identity
import retrieval_reads

_LEDGER = load_source("evidence_explain_ledger", str(Path(__file__).with_name("evidence_ledger.py")))
_REPORTS = load_source("evidence_explain_reports", str(Path(__file__).with_name("evidence_reports.py")))
MAX_LIMIT = 100
MAX_TEXT = 1000


def _clip_fields(item: dict) -> dict:
    clipped = []
    for key, value in item.items():
        if isinstance(value, str) and len(value) > MAX_TEXT:
            item[key] = value[:MAX_TEXT]
            clipped.append(key)
    if clipped:
        item["clippedFields"] = clipped
    return item


def _bundle_version(vault: Path) -> str | None:
    # The catalog excludes the root index, so read it separately with the same
    # bounded snapshot reader and validation rules used by the evidence report.
    budget = maintenance.Budget()
    directory = _REPORTS._LIFECYCLE.secure_dir(vault / "wiki", create=False)
    try:
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                budget.entry()
                if entry.name.casefold() == "index.md":
                    names.append(entry.name)
        if not names:
            return None
        if len(names) != 1:
            raise ValueError("ambiguous root index")
    finally:
        os.close(directory)
    raw, _ = retrieval_reads.read_snapshot(vault, "wiki/" + names[0], budget=budget, allow_root_index=True)
    text = raw.decode("utf-8")
    validator = _REPORTS._VALIDATOR
    if not validator._has_frontmatter_delimiters(text):
        if text.lstrip("\ufeff").startswith("---"):
            raise ValueError("invalid root index frontmatter: invalid opening delimiter")
        return None
    meta, error = validator._parse_frontmatter_yaml(text)
    if error or not isinstance(meta, dict):
        raise ValueError("invalid root index frontmatter: " + (str(error) if error else "expected a YAML mapping"))
    version = meta.get("okf_version")
    if "okf_version" in meta and version not in validator._SUPPORTED_VERSIONS:
        raise ValueError("invalid root index frontmatter: invalid OKF version")
    return version


def _source_identity_invalid(source: dict) -> bool:
    return _LEDGER.source_identity(source["locator"], source["contentHash"]) != source["id"]


def explain(vault: Path, records: dict, pages: dict, hashes: dict, *, page: str, limit: int = 50) -> dict:
    """Explain supplied snapshots, never infer truth or modify the vault.

    ``records`` contains ledger records, ``pages`` is maintenance.scan's page
    mapping, and ``hashes`` maps paths to the scan's raw hexadecimal digests.
    The caller owns snapshot acquisition, selection, and ledger diagnostics.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    if not isinstance(vault, Path) or not isinstance(records, dict) or not isinstance(pages, dict) or not isinstance(hashes, dict):
        raise ValueError("invalid explanation inputs")
    if not _LEDGER._validate_page_path(page) or page not in pages or page not in hashes:
        raise ValueError("page must be a selected scanned wiki page")
    digest = hashes[page]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("page hash must be a raw SHA-256 hex digest")
    scanned = pages[page]
    if not isinstance(scanned, dict) or not isinstance(scanned.get("meta"), dict):
        raise ValueError("invalid scanned page")
    page_identity.require_readable(pages, page)
    meta = scanned["meta"]
    result = {"explanation": "okf-evidence-explain-v1", "page": page, "pageHash": "sha256:" + digest,
              "scope": "Recorded metadata and relationships only; support, review and reconciliation do not establish truth.",
              "status": meta.get("status") if isinstance(meta.get("status"), str) else None, "items": [], "truncated": False}
    _clip_fields(result)
    items = result["items"]

    def add(item: dict) -> bool:
        if len(items) >= limit:
            result["truncated"] = True
            return False
        items.append(_clip_fields(item))
        return True

    def record(identity: str, kind: str) -> dict | None:
        value = records.get(identity)
        if value is None or not isinstance(value, dict) or value.get("kind") != kind:
            return None
        _LEDGER.validate_record(value, expected_id=identity, check_source_identity=False)
        return value

    claims = meta.get("claims", [])
    if claims is None:
        claims = []
    if not isinstance(claims, list):
        claims = [None]
    if not claims:
        add({"kind": "claims", "state": "no-claims-recorded"})
    for identity in claims:
        if len(items) >= limit:
            result["truncated"] = True
            break
        if not isinstance(identity, str):
            add({"kind": "claim", "id": None, "state": "invalid-claim-reference"})
            continue
        claim = record(identity, "claim")
        if claim is None:
            add({"kind": "claim", "id": identity, "state": "missing-claim-record"})
            continue
        add({"kind": "claim", "id": identity, "state": claim["evidenceState"],
             "statement": claim["statement"], "reviewStatus": claim["review"]["status"],
             "uncertainty": claim.get("uncertainty"),
             # Truncation can drop evidence rows; the counts keep contradictions visible.
             "relationCounts": {key: len(claim[key]) for key in ("support", "contradictions")}})
        for relation in ("support", "contradictions"):
            for source_id in claim[relation]:
                if len(items) >= limit:
                    result["truncated"] = True
                    break
                source = record(source_id, "source")
                item = {"kind": "claim-evidence", "claimId": identity, "relation": relation,
                        "id": source_id, "state": "recorded" if source else "missing-source-record"}
                if source:
                    if _source_identity_invalid(source):
                        item["state"] = "invalid-source-identity"
                    item.update(freshness=source["freshness"], reviewStatus=source["review"]["status"],
                                locator=source["locator"])
                add(item)
            if result["truncated"]:
                break
        if result["truncated"]:
            break

    if not result["truncated"]:
        version = _bundle_version(vault)
        sources = meta.get("sources", [])
        if sources is None:
            sources = []
        singleton = meta.get("resource")
        if isinstance(singleton, str):
            sources = [{"resource": singleton}, *sources] if isinstance(sources, list) else [{"resource": singleton}, sources]
        if isinstance(sources, str):
            sources = [sources]
        if not isinstance(sources, list):
            # Preserve the shared report's distinction between a malformed
            # sources container and an invalid entry in a valid list.
            refs = _REPORTS._references({"sources": sources}, vault, records, version, page)
            sources = None
        else:
            if not sources:
                add({"kind": "sources", "state": "no-page-sources-recorded"})
            selected = sources[:max(0, limit - len(items))]
            # Pass the top-level `resource` as one: it resolves differently from a source entry.
            listed = ({"resource": singleton, "sources": selected[1:]} if isinstance(singleton, str) and selected
                      else {"sources": selected})
            refs = _REPORTS._references(listed, vault, records, version, page)
        for ref in refs:
            identity = ref.get("id")
            source = record(identity, "source") if identity else None
            if source and _source_identity_invalid(source):
                ref.setdefault("issues", []).append("invalid-source-identity")
                ref["state"] = "invalid-source-identity"
            add({"kind": "page-source", **ref})
        if sources is not None and len(selected) < len(sources):
            result["truncated"] = True

    if not result["truncated"]:
        # Bound retained baselines even when the supplied ledger is large.
        baselines = heapq.nsmallest(limit + 1, (r for r in records.values()
                                   if isinstance(r, dict) and r.get("kind") == "baseline" and r.get("page") == page),
                                   key=lambda r: str(r.get("id", "")))
        if not baselines:
            add({"kind": "reconciliation", "state": "no-reconciliation-recorded"})
        for baseline in baselines:
            if len(items) >= limit:
                result["truncated"] = True
                break
            _LEDGER.validate_record(baseline, expected_id=baseline.get("id"), check_source_identity=False)
            latest = baseline["history"][-1]
            asset = record(baseline["assetId"], "asset")
            observation = record(latest["observationId"], "observation")
            source = record(latest["sourceId"], "source")
            missing = []
            if asset is None:
                missing.append("missing-baseline-asset")
            if observation is None:
                missing.append("missing-observation-record")
            elif (observation["assetId"] != baseline["assetId"] or observation["sourceId"] != latest["sourceId"]
                  or observation["contentHash"] != latest["contentHash"]):
                missing.append("broken-baseline-history-link")
            if source is None:
                missing.append("missing-source-record")
            else:
                if source["contentHash"] != latest["contentHash"]:
                    missing.append("broken-baseline-source-link")
                if _source_identity_invalid(source):
                    missing.append("invalid-source-identity")
            add({"kind": "reconciliation", "id": baseline["id"], "assetId": baseline["assetId"],
                 "state": "declared-reconciliation", "outcome": latest["outcome"],
                 "reconciledAt": latest["reconciledAt"], "observationId": latest["observationId"],
                 "sourceId": latest["sourceId"], "pageState": "unchanged" if latest["pageHash"] == "sha256:" + digest else "changed",
                 "issues": missing})
    return result
