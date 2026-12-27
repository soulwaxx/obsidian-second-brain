#!/usr/bin/env python3
"""Read-only structural, provenance, and freshness reports for an OKF wiki."""
from __future__ import annotations

from datetime import UTC, date, datetime, time
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from urllib.parse import unquote

from markdown_it import MarkdownIt

from module_loading import load_source
from declared_freshness import _frontmatter, _instant_key, _stale_after
import retrieval_policy

_ROOT = Path(__file__).resolve().parents[1]
_INDEX = load_source("evidence_report_index", str(_ROOT / "scripts/bm25-index.py"))
_MIDDLEWARE = str(_ROOT / "skills/wiki/scripts/okf_mw")
sys.path.insert(0, _MIDDLEWARE)
try:
    _VALIDATOR = load_source("evidence_report_validator", str(Path(_MIDDLEWARE) / "validate.py"))
finally:
    sys.path.remove(_MIDDLEWARE)
_LINT = load_source("evidence_report_lint", str(Path(_MIDDLEWARE) / "lint.py"))
_LIFECYCLE = load_source("evidence_report_lifecycle", str(_ROOT / "scripts/wiki_lifecycle.py"))
_LEDGER = load_source("evidence_report_ledger", str(Path(__file__).with_name("evidence_ledger.py")))


def _citation_marker(state: Any, silent: bool) -> bool:
    match = re.match(r"\[\^([A-Za-z0-9._-]+)\]", state.src[state.pos:state.posMax])
    if match is None or silent:
        return False
    token = state.push("text", "", 0)
    token.content = match.group(0)
    state.pos += len(match.group(0))
    return True


_MARKDOWN = MarkdownIt("commonmark", {"inline_definitions": True})
_MARKDOWN.inline.ruler.before("emphasis", "evidence_citation", _citation_marker)
_MARKDOWN.core.ruler.disable(["text_join"])


class ReportError(ValueError):
    """Report input could not be inspected safely."""


def _unavailable_ledger(error: str, issue: str = "unsafe-ledger-namespace") -> tuple[dict[str, dict], dict[str, Any]]:
    return {}, {"state": "unavailable", "recordCount": 0, "invalidCount": 0,
                "error": error, "issues": [issue]}


def _load_ledger(vault: Path) -> tuple[dict[str, dict], dict[str, Any]]:
    directory = vault / "wiki/meta/evidence"
    try:
        directory_fd = _LIFECYCLE.secure_dir(directory, create=False)
    except FileNotFoundError:
        return {}, {"state": "missing", "recordCount": 0, "invalidCount": 0, "issues": []}
    except OSError as exc:
        return _unavailable_ledger(f"cannot open evidence ledger namespace safely (symlink or unsafe path): {exc}")

    records: dict[str, dict] = {}
    invalid = []
    try:
        try:
            candidates = sorted(os.listdir(directory_fd))
        except OSError as exc:
            return _unavailable_ledger(f"cannot inspect evidence ledger safely: {exc}", "ledger-read-error")
        for name in candidates:
            if not name.endswith(".json"):
                invalid.append({"path": name, "issues": ["unsafe-or-unrecognized-ledger-entry"]})
                continue
            fd = None
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    invalid.append({"path": name, "issues": ["unsafe-or-unrecognized-ledger-entry"]})
                    continue
                fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory_fd)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    invalid.append({"path": name, "issues": ["unsafe-or-unrecognized-ledger-entry"]})
                    continue
                with os.fdopen(fd, "r", encoding="utf-8") as stream:
                    fd = None
                    record = json.load(stream)
                _LEDGER.validate_record(record, expected_id=Path(name).stem, check_source_identity=False)
            except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
                invalid.append({"path": name, "issues": ["unsafe-or-invalid-ledger-record"], "detail": str(exc)})
                continue
            finally:
                if fd is not None:
                    os.close(fd)
            if record["id"] in records:
                invalid.append({"path": name, "issues": ["duplicate-ledger-id"]})
                continue
            records[record["id"]] = record
    finally:
        os.close(directory_fd)
    return records, {"state": "present", "recordCount": len(records), "invalidCount": len(invalid),
                     "invalidRecords": invalid, "issues": ["invalid-ledger-records"] if invalid else []}


def _structural(path: Path, wiki_dir: Path) -> dict[str, Any]:
    try:
        # These pages already exist in the bundle: a non-concept `.md` warns (OKF §3.2).
        result = _VALIDATOR.validate_file(str(path), str(wiki_dir), existing=True)
        structural = {"status": "valid" if result["valid"] else "invalid", "issues": result.get("errors", [])}
        if result.get("warnings"):
            structural["warnings"] = result["warnings"]
        return structural
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        return {"status": "unavailable", "issues": [str(exc)]}


class _BundleEntries:
    """``known`` and ``directories`` for lint's path-field rule, answered from the
    directories a value visits instead of a vault walk.

    Keys are NFC-casefolded bundle-relative paths, as lint builds them. Nothing is
    opened through a symlink; ``unsafe`` records that a lookup met a symlink, a
    special file or an unreadable directory.
    """

    def __init__(self, wiki: Path, listings: dict[Path, dict[str, list[tuple[str, str]]]]):
        self.wiki, self.listings, self.unsafe = wiki, listings, False

    def _listing(self, directory: Path) -> dict[str, list[tuple[str, str]]]:
        listing = self.listings.get(directory)
        if listing is None:
            listing = {}
            descriptor = _LIFECYCLE.secure_dir(directory, create=False)
            try:
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        kind = ("dir" if entry.is_dir(follow_symlinks=False)
                                else "file" if entry.is_file(follow_symlinks=False) else "unsafe")
                        listing.setdefault(_LINT.path_identity(entry.name), []).append((entry.name, kind))
            finally:
                os.close(descriptor)
            self.listings[directory] = listing
        return listing

    def _kind(self, key: str) -> str:
        path, kind = self.wiki, "dir"
        for part in [] if key == "." else key.split("/"):
            if kind != "dir":
                return "missing"
            try:
                matches = self._listing(path).get(part)
            except (OSError, ValueError):
                matches = [(part, "unsafe")]
            if not matches:
                return "missing"
            name, kind = next((match for match in matches if match[1] != "unsafe"), matches[0])
            path = path / name
            if kind == "unsafe":
                self.unsafe = True
                break
        return kind

    def get(self, key: str) -> str | None:
        return key if self._kind(key) == "file" else None

    def __contains__(self, key: str) -> bool:
        return self._kind(key) == "dir"


def _vault_reference(value: str, vault: Path) -> str:
    """Exact lookup of an explicit vault-relative ``wiki/...`` or ``.raw/...`` value."""
    parts = value.removesuffix("/").split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return "unsafe-or-unresolved"
    try:
        parent_fd = _LIFECYCLE.secure_dir(vault.joinpath(*parts[:-1]), create=False)
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unsafe-or-unresolved"
    try:
        try:
            mode = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return "missing"
        if stat.S_ISDIR(mode) or (stat.S_ISREG(mode) and not value.endswith("/")):
            return "resolved-in-vault"
        return "missing" if stat.S_ISREG(mode) else "unsafe-or-unresolved"
    except (OSError, ValueError):
        return "unsafe-or-unresolved"
    finally:
        os.close(parent_fd)


def _local_reference(resource: str, vault: Path, page: str, bundle_version: str | None,
                     may_describe: bool, listings: dict) -> str:
    """State of one path-field value cited by ``page`` (vault-relative ``wiki/...``).

    The rule is link lint's (OKF §6). Two explicit vault-relative prefixes are
    also accepted: ``.raw/`` (outside the bundle) and ``wiki/``, which wins when
    it names something and otherwise falls through to lint's rule.
    """
    resource = resource.strip()
    value = resource.split("#", 1)[0].split("?", 1)[0]
    if not value:
        return "unresolved"
    if _LINT._URI_SCHEME_RE.match(value) or value.startswith("//"):
        return "external-unchecked"
    explicit = value.startswith(("wiki/", ".raw/"))
    if explicit:
        state = _vault_reference(value, vault)
        if state == "missing" and unquote(value) != value:
            state = _vault_reference(unquote(value), vault)
        if state != "missing" or value.startswith(".raw/"):
            return state
    elif "\0" in unquote(resource):
        return "unsafe-or-unresolved"
    entries = _BundleEntries(vault / "wiki", listings)
    outcome, _ = _LINT._resolve_path_field(
        resource, may_describe, page.removeprefix("wiki/"), entries, entries, ".",
        bundle_version != _LINT.UPGRADE_TARGET)
    if entries.unsafe:
        return "unsafe-or-unresolved"
    if outcome in {"edge", "fallback"}:
        return "resolved-in-vault"
    if explicit:
        return "missing"
    # Past the URI check, lint skips only dot-paths and paths leaving the bundle: neither is opened.
    return {"skip": "unsafe-or-unresolved", "descriptor": "external-unchecked", "broken": "missing"}[outcome]


def _references(metadata: dict[str, Any], vault: Path, records: dict[str, dict], bundle_version: str | None,
                page: str, listings: dict | None = None) -> list[dict[str, Any]]:
    listings = {} if listings is None else listings
    entries = metadata.get("sources", [])
    if entries is None:
        entries = []
    singleton = metadata.get("resource")
    if isinstance(singleton, str):
        entries = [{"resource": singleton}, *entries] if isinstance(entries, list) else [{"resource": singleton}, entries]
    if isinstance(entries, str):
        entries = [entries]
    elif not isinstance(entries, list):
        return [{"id": None, "resource": None, "state": "invalid-source-metadata",
                 "issues": ["sources-must-be-string-list-or-mappings"]}]
    result = []
    source_records = {identity: record for identity, record in records.items() if record["kind"] == "source"}
    for index, entry in enumerate(entries):
        if isinstance(entry, str):
            result.append({"id": None, "resource": entry, "state": "invalid-legacy-provenance" if bundle_version == "0.3" else "legacy-source-unchecked"})
            continue
        if not isinstance(entry, dict):
            result.append({"id": None, "resource": None, "state": "invalid-source-reference",
                           "issues": ["source-entry-must-be-string-or-mapping"]})
            continue
        identity = entry.get("id")
        resource = entry.get("resource")
        safe_identity = identity if isinstance(identity, str) else None
        safe_resource = resource if isinstance(resource, str) else None
        issues = []
        if identity is not None and safe_identity is None:
            issues.append("invalid-source-id")
        if resource is not None and safe_resource is None:
            issues.append("invalid-source-resource")
        # Only a `sources[].resource` may be a scope descriptor, never the top-level `resource`.
        may_describe = index > 0 or not isinstance(singleton, str)
        resource_state = (_local_reference(safe_resource, vault, page, bundle_version, may_describe, listings)
                          if safe_resource is not None else None)
        source_record = source_records.get(safe_identity) if safe_identity else None
        if source_record is not None:
            state = {"current": "ledger-source-current", "stale": "ledger-source-stale", "unknown": "ledger-source-currentness-unknown"}[source_record["freshness"]]
            if safe_resource is not None:
                if safe_resource != source_record["locator"]:
                    issues.append("ledger-resource-mismatch")
                if resource_state == "missing":
                    issues.append("referenced-resource-missing")
                elif resource_state == "unsafe-or-unresolved":
                    issues.append("referenced-resource-unsafe-or-unresolved")
                elif resource_state == "unresolved":
                    issues.append("referenced-resource-unresolved")
        elif safe_resource is not None:
            state = resource_state
        elif safe_identity is not None:
            state = "missing-source-record" if safe_identity.startswith("source-") else "reference-id-only-unverified"
        else:
            state = "invalid-source-reference"
            if not issues:
                issues.append("source-reference-needs-id-or-resource")
        reference = {"id": safe_identity, "resource": safe_resource, "state": state}
        if source_record is not None and resource_state is not None:
            reference["resourceState"] = resource_state
        if issues:
            reference["issues"] = issues
        result.append(reference)
    return result


def _markdown_citations(text: str) -> set[str]:
    text = re.sub(r"\A(?:\ufeff)?---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", "", text, count=1, flags=re.MULTILINE | re.DOTALL)
    environment: dict[str, Any] = {}
    tokens = _MARKDOWN.parse(text, environment)
    identities = set()
    for token in tokens:
        if token.type == "definition":
            match = re.fullmatch(r"\^([A-Za-z0-9._-]+)", token.meta.get("label", ""), flags=re.IGNORECASE)
            if match:
                identities.add(match.group(1))
            continue
        if token.type != "inline":
            continue
        children = token.children or []
        for child in children:
            if child.type == "text":
                identities.update(re.findall(r"\[\^([A-Za-z0-9._-]+)\]", child.content))
        for index, child in enumerate(children):
            if child.type != "link_open" or index + 2 >= len(children):
                continue
            label = children[index + 1]
            if label.type == "text" and children[index + 2].type == "link_close":
                match = re.fullmatch(r"\^([A-Za-z0-9._-]+)", label.content)
                if match:
                    identities.add(match.group(1))
    return identities


def _citations(text: str, metadata: dict[str, Any]) -> list[dict[str, str]]:
    source_entries = metadata.get("sources", [])
    source_ids = {entry.get("id") for entry in source_entries
                  if isinstance(entry, dict) and isinstance(entry.get("id"), str)} if isinstance(source_entries, list) else set()
    result = []
    identities = _markdown_citations(text)
    for identity in sorted(identities):
        result.append({"id": identity, "state": "source-entry-present" if identity in source_ids else "missing-source-entry"})
    return result


def _claim_summary(record: dict[str, Any], records: dict[str, dict]) -> dict[str, Any]:
    issues = []
    evidence = []
    for relation in ("support", "contradictions"):
        for source_id in record[relation]:
            source = records.get(source_id)
            if source is None or source.get("kind") != "source":
                issues.append("missing-source-record")
                evidence.append({"id": source_id, "relation": relation, "state": "missing-source-record"})
            else:
                freshness = source["freshness"]
                if freshness == "stale":
                    issues.append("stale-source-record")
                evidence.append({"id": source_id, "relation": relation, "state": freshness,
                                 "reviewStatus": source["review"]["status"]})
    if record["contradictions"]:
        issues.append("contradictory-evidence-recorded")
    if record["evidenceState"] == "provisional":
        issues.append("provisional-claim")
    return {"id": record["id"],
            "state": "contradictory-evidence-recorded" if record["contradictions"] else record["evidenceState"],
            "reviewStatus": record["review"]["status"], "support": record["support"],
            "contradictions": record["contradictions"], "evidence": evidence,
            "uncertainty": record.get("uncertainty"), "issues": sorted(set(issues))}


def _claims(metadata: dict[str, Any], records: dict[str, dict]) -> list[dict[str, Any]]:
    linked = metadata.get("claims", [])
    if linked is None:
        return []
    if not isinstance(linked, list):
        return [{"id": None, "state": "invalid-claim-reference", "issues": ["claims-must-be-list"]}]
    by_id = {identity: record for identity, record in records.items() if record["kind"] == "claim"}
    result = []
    for identity in linked:
        if not isinstance(identity, str):
            result.append({"id": None, "state": "invalid-claim-reference", "issues": ["claim-id-must-be-string"]})
            continue
        record = by_id.get(identity)
        if record is None:
            result.append({"id": identity, "state": "missing-claim-record", "issues": ["missing-claim-record"]})
            continue
        result.append(_claim_summary(record, records))
    return result


def build_report(vault: Path, as_of: str | date | None = None) -> dict[str, Any]:
    """Return a read-only evidence report; no result asserts factual truth."""
    as_of_text = as_of if isinstance(as_of, str) else None
    if as_of is None:
        as_of = datetime.now().astimezone()
    elif isinstance(as_of, str):
        as_of, _ = _stale_after(as_of, strict=True)
    if not isinstance(as_of, date) or (isinstance(as_of, datetime) and as_of.utcoffset() is None):
        raise ReportError("--as-of must be an ISO date (YYYY-MM-DD) or a date-time with an offset")
    instant = as_of if isinstance(as_of, datetime) else datetime.combine(as_of, time.min, UTC)
    report_date = instant.date()
    vault = Path(vault).expanduser().resolve(strict=True)
    wiki = vault / "wiki"
    if not wiki.is_dir() or wiki.is_symlink():
        raise ReportError("wiki directory is missing or symlinked")
    bundle_version, root_error = _VALIDATOR._bundle_version_info(wiki / "index.md", wiki)
    if root_error:
        raise ReportError(root_error)
    strict = bundle_version == "0.3"
    report_as_of = (as_of_text if strict and as_of_text and isinstance(as_of, datetime)
                    else (as_of if strict else report_date).isoformat())
    records, ledger = _load_ledger(vault)
    candidates = sorted(path for path in wiki.rglob("*") if path.is_file() and path.name.casefold().endswith(".md")
                        and _INDEX.eligible(path, vault))
    pages = []
    listings: dict = {}
    baselines_by_page: dict[str, list[dict[str, Any]]] = {}
    for record in records.values():
        if record["kind"] == "baseline":
            baselines_by_page.setdefault(record["page"], []).append(record)
    excluded = set()
    for path in candidates:
        relative = path.relative_to(vault).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            # The declaration of an undecodable page still applies; its decode error would quote it.
            if isinstance(exc, UnicodeError) and not retrieval_policy.discoverable(
                    path.read_bytes().decode("utf-8", "replace")):
                excluded.add(relative)
                continue
            pages.append({"path": relative, "structuralValidity": {"status": "unavailable", "issues": [str(exc)]},
                          "freshness": {"status": "unknown", "issues": []}, "references": [], "claims": [], "issues": ["page-unavailable"]})
            continue
        if not retrieval_policy.discoverable(text):
            excluded.add(relative)
            continue
        metadata = _frontmatter(text, strict)
        validation = _structural(path, wiki)
        freshness_issues = []
        stale_after = metadata.get("stale_after")
        expiry, stale_after_json = _stale_after(stale_after, strict)
        if stale_after is None or (strict and stale_after == ""):
            freshness_status = "unknown"
        elif expiry is None:
            freshness_status = "unknown"
            freshness_issues.append("invalid-stale-after")
        else:
            if isinstance(expiry, datetime):
                stale = _instant_key(expiry, stale_after_json) < _instant_key(instant, as_of_text)
            else:
                stale = expiry < report_date
            freshness_status = "stale" if stale else "current-through-as-of"
        references = _references(metadata, vault, records, bundle_version, relative, listings)
        citations = _citations(text, metadata)
        claims = _claims(metadata, records)
        issues = list(freshness_issues)
        issues.extend("missing-citation-source-entry" for citation in citations if citation["state"] == "missing-source-entry")
        issues.extend(reference["state"] for reference in references if reference["state"] not in {"resolved-in-vault", "external-unchecked", "legacy-source-unchecked", "reference-id-only-unverified", "ledger-source-current", "ledger-source-currentness-unknown"})
        for reference in references:
            issues.extend(reference.get("issues", []))
        for claim in claims:
            issues.extend(claim["issues"])
        issues.extend(ledger["issues"])
        review_meta = metadata.get("verified")
        review_status = metadata.get("status")
        review_issues = []
        if "status" in metadata and not isinstance(review_status, str):
            review_status = None
            review_issues.append("invalid-review-status")
        issues.extend(review_issues)
        page_baselines = []
        for record in baselines_by_page.get(relative, []):
            history = record["history"]
            page_baselines.append({"id": record["id"], "assetId": record["assetId"],
                                   "history": history, "latest": history[-1],
                                   "state": "declared-reconciliation-not-factual-verification"})
        pages.append({"path": relative, "structuralValidity": validation,
                      "freshness": {"status": freshness_status, "asOf": report_as_of, "staleAfter": stale_after_json,
                                    "issues": freshness_issues},
                      "review": {"status": review_status,
                                 "verificationMetadata": "present-unverified-by-report" if review_meta else "absent"},
                      "references": references, "citations": citations, "claims": claims,
                      "baselines": page_baselines, "issues": sorted(set(issues))})
    claim_records = [record for record in records.values() if record["kind"] == "claim"]
    source_records = [record for record in records.values() if record["kind"] == "source"]
    asset_records = [record for record in records.values() if record["kind"] == "asset"]
    observation_records = [record for record in records.values() if record["kind"] == "observation"]
    baseline_records = [record for record in records.values() if record["kind"] == "baseline"]
    observation_reports = [{**record, "reportState": "recorded-observation-not-reconciliation-or-review"}
                           for record in observation_records]
    baseline_reports = [{**record, "reportState": "declared-reconciliation-not-factual-verification"}
                        for record in baseline_records if record["page"] not in excluded]
    source_reports = [{"id": record["id"], "locator": record["locator"], "contentHash": record["contentHash"],
                       "freshness": record["freshness"], "reviewStatus": record["review"]["status"]}
                      for record in source_records]
    claim_reports = [_claim_summary(record, records) for record in claim_records]
    return {"report": "okf-evidence-report-v1", "vault": str(vault), "asOf": report_as_of,
            "scope": "read-only structural and reference metadata; no factual truth verification",
            "ledger": ledger,
            "ledgerSummary": {"sources": len(source_records), "claims": len(claim_records),
                              "assets": len(asset_records), "observations": len(observation_records),
                              "baselines": len(baseline_records),
                              "staleSources": sum(record["freshness"] == "stale" for record in source_records),
                              "unknownFreshnessSources": sum(record["freshness"] == "unknown" for record in source_records),
                              "contradictoryClaims": sum(bool(record["contradictions"]) for record in claim_records)},
            "sources": source_reports, "claims": claim_reports,
            "assets": asset_records, "observations": observation_reports, "baselines": baseline_reports,
            "pages": pages, **({"policyOmitted": True} if excluded else {})}
