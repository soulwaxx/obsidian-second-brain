"""`obsidian-second-brain okf-upgrade`: reviewed, recoverable upgrade of a wiki bundle to a newer OKF version.

    okf-upgrade --vault V --to 0.3                                  read-only report, per-page findings with --json
    okf-upgrade --vault V --to 0.3 --plan [--mapping m.json] [--steps ...] [--assume-offset Z]
                                                                    prints the plan and its planHash; writes nothing
    okf-upgrade <same arguments> --apply --confirm <planHash>       recomputes the plan, refuses any mismatch, then
                                                                    writes one finalized `okf-upgrade` batch
    okf-upgrade --vault V --to 0.3 --recover --confirm <planHash>   resumes an interrupted apply

The steps are text edits inside each page's frontmatter (`okf_upgrade_edits.py`), so unchanged values are never
re-serialized. The report and the version step's readiness check reuse lint.py (and through it validate.py); the
writes go through the batch engine (wiki_batch.py: journal, lifecycle finalize, navigation, log, BM25 refresh).
CLI only: not an MCP or Pi tool, and never implicit on finalize or sync.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from module_loading import load_source

EDITS = load_source("okf_upgrade_edits", str(Path(__file__).with_name("okf_upgrade_edits.py")))
BATCH = load_source("okf_upgrade_batch", str(Path(__file__).with_name("wiki_batch.py")))
LINT, VALIDATE = EDITS.LINT, EDITS.VALIDATE

# A new OKF version adds an entry here (its steps, in the order they run) and its edit functions.
STEPS_BY_TARGET = {"0.3": ("status", "sources", "timestamps", "x-keys", "legacy-updated", "version")}
# Key renames and the version bump are always explicit; the default migration steps stay unchanged.
DEFAULT_STEPS = {"0.3": ("status", "sources", "timestamps")}
SCAN_DEADLINE = 600.0
LABELS = {**LINT.UPGRADE_BLOCKING_LABELS, **LINT.UPGRADE_INFORMATIONAL_LABELS}


class UpgradeError(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.extra = code, extra


@dataclass
class Context:
    """What the steps read, and the findings they report."""

    wiki_dir: Path
    steps: tuple[str, ...]
    mapping: dict[str, Any]
    assume_offset: str | None
    declared: str | None
    paths: Any
    unmapped: dict[str, list[str]] = field(default_factory=dict)
    needs_superseded_by: list[str] = field(default_factory=list)
    used_superseded_by: set[str] = field(default_factory=set)
    invalid_superseded_by: list[dict[str, str]] = field(default_factory=list)
    sources_without_resource: list[dict[str, Any]] = field(default_factory=list)
    unconvertible_sources: list[dict[str, Any]] = field(default_factory=list)
    naive_timestamps: list[dict[str, str]] = field(default_factory=list)
    unfixable_timestamps: list[dict[str, str]] = field(default_factory=list)
    manual: list[dict[str, str]] = field(default_factory=list)
    unparseable: list[dict[str, str]] = field(default_factory=list)

    @property
    def fallback(self) -> bool:
        return self.declared != EDITS.TARGET

    @property
    def version_step(self) -> bool:
        return "version" in self.steps


@dataclass
class Operation:
    rel: str
    before: str
    after: str
    before_hash: str
    edits: list[Any]


@dataclass
class Plan:
    target: str
    steps: tuple[str, ...]
    vault: Path
    mapping: dict[str, Any]
    assume_offset: str | None
    scan_digest: str
    operations: list[Operation]
    context: Context
    stopped: list[dict[str, Any]]
    remaining: dict[str, Any]
    version: dict[str, Any]
    plan_hash: str | None = None
    bundle: dict[str, Any] | None = None
    binding: dict[str, Any] | None = None


# -- inputs ---------------------------------------------------------------------------

def load_mapping(path: str | None) -> dict[str, Any]:
    """The mapping file, validated and normalized (the normalized form is part of the plan hash)."""
    mapping: dict[str, Any] = {"status": {}, "keepOriginalAs": None, "supersededBy": {}, "renameKeys": []}
    if path is None:
        return mapping
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise UpgradeError("invalid-mapping", f"cannot read the mapping file {path}: {exc}") from exc

    def bad(message: str) -> UpgradeError:
        return UpgradeError("invalid-mapping", f"mapping file {path}: {message}")

    if not isinstance(raw, dict) or set(raw) - set(mapping):
        raise bad("must be an object with only status, keepOriginalAs, supersededBy and renameKeys")
    status = raw.get("status", {})
    if not isinstance(status, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in status.items()):
        raise bad("status must map each old value (string) to a new value (string)")
    for old, new in status.items():
        if new not in LINT.STATUS_VOCABULARY:
            raise bad(f"status {old!r} maps to {new!r}, which is not one of {'/'.join(LINT.STATUS_VOCABULARY)}")
        if old in LINT.STATUS_VOCABULARY:
            raise bad(f"status {old!r} is already in the vocabulary and cannot be remapped")
    keep = raw.get("keepOriginalAs")
    if status and not (isinstance(keep, str) and EDITS.KEY_RE.fullmatch(keep) and keep.startswith("x-")):
        raise bad("keepOriginalAs is required with a status mapping and must be an extension key such as x-osb-status")
    successors = raw.get("supersededBy", {})
    if not isinstance(successors, dict) or not all(
            isinstance(k, str) and (v is None or (isinstance(v, str) and v.strip())) for k, v in successors.items()):
        raise bad("supersededBy must map a page path (relative to wiki/) to a target path, or to null for none")
    renames = raw.get("renameKeys", [])
    if not isinstance(renames, list) or not all(isinstance(k, str) and EDITS.KEY_RE.fullmatch(k) for k in renames):
        raise bad("renameKeys must be a list of key names")
    for name in renames:
        if name in LINT.OKF_KEYS or name.startswith("x-"):
            raise bad(f"renameKeys: {name!r} is an OKF key or already an x- extension key")
        if name in EDITS.PACKAGE_READ_KEYS:
            raise bad(f"renameKeys: {name!r} is read unprefixed ({EDITS.PACKAGE_READ_KEYS[name]}); renaming it would "
                      "break that reader, so rename it by hand if you accept that")
    if isinstance(keep, str) and keep in {EDITS.PREFIX + name for name in renames}:
        raise bad(f"keepOriginalAs {keep!r} is the key renameKeys would create ({keep[len(EDITS.PREFIX):]!r} -> {keep!r}); "
                  "the page would get two keys with that name")
    return {"status": dict(sorted(status.items())), "keepOriginalAs": keep, "supersededBy": dict(sorted(successors.items())),
            "renameKeys": sorted(set(renames))}


def parse_steps(target: str, value: str | None) -> tuple[str, ...]:
    available = STEPS_BY_TARGET[target]
    if value is None:
        return DEFAULT_STEPS[target]
    chosen = [item.strip() for item in value.split(",") if item.strip()]
    unknown = [item for item in chosen if item not in available]
    if unknown or not chosen:
        raise UpgradeError("invalid-steps", f"--steps takes a comma-separated list of {', '.join(available)}"
                           + (f"; unknown: {', '.join(unknown)}" if unknown else ""))
    return tuple(step for step in available if step in chosen)


# -- report ---------------------------------------------------------------------------

def build_report(vault: Path, target: str) -> dict[str, Any]:
    require_yaml()
    findings: dict[str, list[dict[str, Any]]] = {}
    readiness = LINT.okf_upgrade_readiness(vault, deadline=SCAN_DEADLINE, findings=findings)
    root = vault / "wiki/index.md"
    metadata: dict[str, Any] = {"present": root.is_file(), "okfVersion": readiness["declared"], "bundleMetadata": [], "extensionKeys": []}
    if metadata["present"]:
        data, _ = VALIDATE._parse_frontmatter_yaml(root.read_text(encoding="utf-8"))
        keys = [key for key in data if isinstance(key, str)] if isinstance(data, dict) else []
        metadata["bundleMetadata"] = [key for key in ("title", "description", "license") if key in keys]
        metadata["extensionKeys"] = [key for key in keys if key not in ("okf_version", "title", "description", "license")]
    ordered = {category: sorted(findings.get(category, []), key=lambda item: (item["path"].casefold(), item["path"]))
               for category in (*readiness["counts"], *readiness["informational"])}
    return {"operation": "okf-upgrade", "mode": "report", "target": target, "vault": str(vault), **readiness,
            "rootIndex": metadata, "findings": ordered}


def print_report(report: dict[str, Any]) -> None:
    state = "ready" if report["ready"] else "not ready"
    print(f"OKF upgrade report: declared {report['declared'] or 'none'}, {state} for {report['target']} "
          f"({report['pagesScanned']} pages scanned{'' if report['complete'] else ', scan incomplete'})")
    for group in ("counts", "informational"):
        for key, count in report[group].items():
            if count:
                paths = sorted({item["path"] for item in report["findings"][key]})
                shown = ", ".join(paths[:3]) + (f", +{len(paths) - 3} more" if len(paths) > 3 else "")
                print(f"  {'blocking' if group == 'counts' else 'info':8} {count:5} {LABELS[key]} ({shown})")
    root = report["rootIndex"]
    print(f"  root index.md: okf_version {root['okfVersion'] or 'none'}; bundle metadata: "
          f"{', '.join(root['bundleMetadata']) or 'none'}; extension keys: {', '.join(root['extensionKeys']) or 'none'}")
    print("Per-page findings: add --json. Next: okf-upgrade --to " + report["target"] + " --plan (see --help)")


# -- plan -----------------------------------------------------------------------------

def require_yaml() -> None:
    if VALIDATE.yaml is None:
        raise UpgradeError("dependency-missing", "PyYAML is required to read frontmatter; install requirements.txt")


def build_plan(vault: Path, target: str, steps: tuple[str, ...], mapping: dict[str, Any], assume_offset: str | None) -> Plan:
    """Compute every edit from the current files; nothing is written."""
    require_yaml()
    wiki_dir, entries = LINT.okf_upgrade_pages(vault)
    context = Context(wiki_dir=wiki_dir, steps=steps, mapping=mapping, assume_offset=assume_offset,
                      declared=LINT.declared_version(wiki_dir), paths=LINT.BundlePaths(rel for _, rel in entries))
    digest = hashlib.sha256()
    operations: list[Operation] = []
    for path, rel in entries:
        if rel != "index.md" and not LINT.is_upgrade_candidate(rel):
            continue
        raw = path.read_bytes()
        digest.update(f"{rel}\0{BATCH.sha(raw)}\n".encode())  # any change to any page stales the plan
        if rel == "index.md":
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            context.unparseable.append({"path": rel, "error": "not valid UTF-8"})
            continue
        if not VALIDATE._has_frontmatter_delimiters(text):
            continue  # not a concept (OKF §3.2)
        page = EDITS.Page(rel, text)
        if page.error is not None:
            context.unparseable.append({"path": rel, "error": page.error})
            continue
        page_type = page.data.get("type")
        if page_type is None or (isinstance(page_type, str) and not page_type.strip()):
            continue
        draft = EDITS.Draft()
        for step in steps:
            if step in EDITS.STEPS:
                EDITS.STEPS[step](page, context, draft)
        context.manual += [{"path": rel, **item, **({"reason": page.unsafe} if page.unsafe else {})} for item in draft.manual]
        if draft.edits:
            after, reason = EDITS.finish(page, draft, context)
            if after is None:
                context.manual.append({"path": rel, "step": "+".join(sorted({edit.step for edit in draft.edits})), "reason": reason})
            else:
                operations.append(Operation(rel, text, after, BATCH.sha(raw), [EDITS.describe(text, edit) for edit in
                                                                              sorted(draft.edits, key=lambda e: (e.start, e.end))]))
    stopped: list[dict[str, Any]] = []
    if context.unmapped:
        stopped.append({"code": "unmapped-status", "message": "status values without a mapping: " + ", ".join(
            f"{value} ({len(pages)})" for value, pages in sorted(context.unmapped.items())) + "; add them to the mapping file"})
    if context.invalid_superseded_by:
        stopped.append({"code": "invalid-superseded-by", "message": "supersededBy targets that do not resolve to a page: " + ", ".join(
            f"{item['path']} -> {item['target']}" for item in context.invalid_superseded_by)})
    texts = {operation.rel: operation.after for operation in operations}
    projected = LINT.okf_upgrade_readiness(vault, deadline=SCAN_DEADLINE, texts=texts)
    remaining = {"ready": projected["ready"], "complete": projected["complete"], "counts": projected["counts"]}
    version = {"requested": "version" in steps, "status": None, "reason": None}
    if "version" in steps:
        stopped += plan_version(vault, context, projected, operations, version)
    operations.sort(key=lambda op: (op.rel == "index.md", op.rel.casefold(), op.rel))
    return Plan(target, steps, vault, mapping, assume_offset, digest.hexdigest(), operations, context, stopped, remaining, version)


def plan_version(vault: Path, context: Context, projected: dict[str, Any], operations: list[Operation],
                 version: dict[str, Any]) -> list[dict[str, Any]]:
    """Add the root index edit when the bundle would be ready for the target; otherwise report why not."""
    root = vault / "wiki/index.md"
    try:
        raw = root.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        reason = f"the root wiki/index.md cannot be read: {exc}"
    else:
        edit, reason, expected = EDITS.plan_version(text)
        if reason is None and edit is None:
            version["status"] = "already-declared"
            return []
        if reason is None and (not projected["complete"] or not projected["ready"]):
            blocking = ", ".join(f"{count} {LABELS[key]}" for key, count in projected["counts"].items() if count)
            reason = ("readiness scan did not complete" if not projected["complete"] else
                      f"the bundle would not be ready for {EDITS.TARGET} after this plan ({blocking})")
        if reason is None:
            after = EDITS.apply_edits(text, [edit])
            data, error = VALIDATE._parse_frontmatter_yaml(after)
            errors = VALIDATE._validate_frontmatter(data, "index.md", root, EDITS.TARGET, [], context.wiki_dir) if error is None else []
            if error is not None or data != expected or list(data) != list(expected) or errors:
                reason = "the root index.md edit did not re-parse to the intended frontmatter"
            else:
                operations.append(Operation("index.md", text, after, BATCH.sha(raw), [EDITS.describe(text, edit)]))
                version["status"] = "planned"
                return []
    version.update({"status": "blocked", "reason": reason})
    return [{"code": "version-blocked", "message": f"the version step is refused: {reason}"}]


def seal(plan: Plan, config: Path) -> None:
    """Bind the plan to the batch engine's own approval hash (which covers the vault, config and content)."""
    if plan.stopped or not plan.operations:
        return
    plan.bundle = {"version": 1, "operations": [
        {"path": f"wiki/{op.rel}", "expectedHash": op.before_hash, "content": op.after} for op in plan.operations]}
    reviewed = BATCH.inspect(plan.vault, plan.bundle, config, "okf-upgrade")
    plan.binding = {"command": "okf-upgrade", "target": plan.target, "steps": list(plan.steps), "vault": str(plan.vault),
                    "mapping": plan.mapping, "assumeOffset": plan.assume_offset, "scan": plan.scan_digest,
                    "operations": [{"path": op.rel, "beforeHash": op.before_hash, "afterHash": BATCH.sha(op.after.encode("utf-8"))}
                                   for op in plan.operations],
                    "ledgerPlanHash": reviewed["planHash"]}
    plan.plan_hash = BATCH.sha(BATCH.canonical_json(plan.binding))


def public_plan(plan: Plan, mode: str) -> dict[str, Any]:
    context = plan.context
    by_step: dict[str, int] = {}
    for op in plan.operations:
        for step in {edit["step"] for edit in op.edits}:
            by_step[step] = by_step.get(step, 0) + 1
    findings = {
        "unmappedStatus": {value: sorted(pages) for value, pages in sorted(context.unmapped.items())},
        "needsSupersededBy": sorted(context.needs_superseded_by),
        "invalidSupersededBy": context.invalid_superseded_by,
        "unusedSupersededBy": sorted(set(context.mapping["supersededBy"]) - context.used_superseded_by),
        "unconvertibleSources": context.unconvertible_sources,
        "sourcesWithoutResource": context.sources_without_resource,
        "naiveTimestamps": context.naive_timestamps,
        "unfixableTimestamps": context.unfixable_timestamps,
        "manualEdit": context.manual,
        "unparseable": context.unparseable,
    }
    return {"operation": "okf-upgrade", "mode": mode, "target": plan.target, "vault": str(plan.vault),
            "steps": list(plan.steps), "assumeOffset": plan.assume_offset, "planHash": plan.plan_hash,
            "stopped": plan.stopped, "empty": not plan.operations,
            "summary": {"pages": len(plan.operations), "edits": sum(len(op.edits) for op in plan.operations), "byStep": dict(sorted(by_step.items()))},
            "operations": [{"path": f"wiki/{op.rel}", "steps": sorted({edit["step"] for edit in op.edits}),
                            "beforeHash": op.before_hash, "afterHash": BATCH.sha(op.after.encode("utf-8")), "edits": op.edits}
                           for op in plan.operations],
            "findings": findings, "version": plan.version, "remaining": plan.remaining}


def print_plan(output: dict[str, Any], argv: list[str]) -> None:
    summary = output["summary"]
    print(f"OKF {output['target']} upgrade plan ({', '.join(output['steps'])}): {summary['pages']} page(s), {summary['edits']} edit(s)")
    for item in output["operations"]:
        print(f"\n{item['path']}  [{', '.join(item['steps'])}]")
        for edit in item["edits"]:
            print(f"  line {edit['line']}: {edit['summary']}")
            for line in edit["before"].splitlines():
                print(f"    - {line}")
            for line in edit["after"].splitlines():
                print(f"    + {line}")
    findings = output["findings"]
    for label, key in (("Unmapped status values", "unmappedStatus"), ("Held for a superseded_by target (add to supersededBy, null for none)", "needsSupersededBy"),
                       ("superseded_by targets that do not resolve", "invalidSupersededBy"), ("supersededBy entries not used", "unusedSupersededBy"),
                       ("Unconvertible sources (page skipped)", "unconvertibleSources"), ("Sources without a resource (cannot be synthesized)", "sourcesWithoutResource"),
                       ("Timestamps without an offset (pass --assume-offset Z|+hh:mm)", "naiveTimestamps"), ("Timestamps an offset cannot fix", "unfixableTimestamps"),
                       ("Pages needing a manual edit", "manualEdit"), ("Unparseable pages", "unparseable")):
        if findings[key]:
            print(f"\n{label}: {len(findings[key])}")
            for item in (findings[key].items() if isinstance(findings[key], dict) else findings[key]):
                print(f"  {item[0]}: {', '.join(item[1])}" if isinstance(item, tuple) else
                      f"  {item}" if isinstance(item, str) else "  " + ", ".join(f"{k}={v}" for k, v in item.items()))
    version = output["version"]
    if version["requested"]:
        print(f"\nVersion step: {version['status']}" + (f" ({version['reason']})" if version["reason"] else ""))
    remaining = output["remaining"]
    blocking = ", ".join(f"{count} {LABELS[key]}" for key, count in remaining["counts"].items() if count)
    print(f"\nAfter this plan: {'ready' if remaining['ready'] else 'not ready'} for {output['target']}" + (f" ({blocking})" if blocking else ""))
    for stop in output["stopped"]:
        print(f"STOPPED: {stop['message']}", file=sys.stderr)
    if output["planHash"]:
        print(f"\nPlan hash: {output['planHash']}")
        print("Apply: " + shlex.join([*argv, "--apply", "--confirm", output["planHash"]]))
    elif not output["stopped"]:
        print("\nNothing to upgrade with these steps.")


# -- apply and recover ----------------------------------------------------------------

def journal_for(vault: Path, plan_hash: str) -> dict[str, Any] | None:
    """The okf-upgrade journal approved under this CLI plan hash (unfinished first), or None."""
    try:
        return BATCH._load_journal(vault, BATCH.batch_for_plan(vault, plan_hash, field="cliPlanHash", authority="okf-upgrade"))
    except BATCH.BatchError:
        return None


def command_for(vault: Path, config: Path | str, target: str) -> list[str]:
    """The start of every printed command. Approval binds the config's absolute path, so it is always named:
    another shell's OBSIDIAN_AGENT_CONFIG, default config or working directory must not change the selection."""
    return ["obsidian-second-brain", "okf-upgrade", "--vault", str(vault), "--config", str(config), "--to", target]


def recover_hint(vault: Path, config: Path | str, target: str, plan_hash: str) -> str:
    return "recover with: " + shlex.join([*command_for(vault, config, target), "--recover", "--confirm", plan_hash])


def unfinished_hint(vault: Path, target: str, journal: dict[str, Any]) -> str:
    """The command that finishes this batch, under the config it was approved with, which may not be this run's."""
    config = journal["config"]["path"]
    if BATCH.rollback_started(journal):  # recovery refuses it
        return "finish the rollback with: " + shlex.join([
            "obsidian-second-brain", "batch-rollback", "--vault", str(vault), "--config", config, "--batch-id", journal["batchId"]])
    return recover_hint(vault, config, target, journal["cliPlanHash"])


def result_of(mode: str, plan_hash: str, batch: dict[str, Any], pages: int | None = None) -> dict[str, Any]:
    return {"operation": "okf-upgrade", "mode": mode, "planHash": plan_hash, "batchId": batch["batchId"],
            "phase": batch["phase"], "noop": bool(batch.get("noop")), **({"pages": pages} if pages is not None else {})}


def earlier_batch(vault: Path, target: str, confirm: str) -> dict[str, Any] | None:
    """The result of this plan's completed batch, or None; an unfinished okf-upgrade batch is refused by name.

    Runs before the plan is rebuilt: an interrupted apply changed pages, and the mapping file may be gone."""
    existing = journal_for(vault, confirm)
    if existing is not None:
        if existing["phase"] == "complete":
            return result_of("apply", confirm, {**existing, "noop": True})
        raise UpgradeError("batch-unfinished", f"this plan's batch {existing['batchId']} was interrupted ({existing['phase']}); "
                           + unfinished_hint(vault, target, existing))
    pending = [item for item in BATCH.batch_status(vault)["unfinished"] if item["authority"] == "okf-upgrade"]
    if pending:
        raise UpgradeError("batch-unfinished", "an earlier okf-upgrade batch is unfinished; "
                           + unfinished_hint(vault, target, BATCH._load_journal(vault, pending[0]["batchId"])))
    return None


def apply_plan(plan: Plan, config: Path, confirm: str) -> dict[str, Any]:
    seal(plan, config)
    if plan.plan_hash != confirm:
        raise UpgradeError("stale-plan", "stale or unconfirmed plan: the vault, mapping or options changed since --plan; "
                           + (f"preview again (hash {plan.plan_hash})" if plan.plan_hash else "the current plan is empty or stopped"))
    persisted: list[bool] = []
    try:
        batch = BATCH.apply(plan.vault, plan.bundle, config, plan.binding["ledgerPlanHash"], "okf-upgrade",
                            cli_binding=plan.binding, cli_plan_hash=plan.plan_hash, on_persisted=lambda: persisted.append(True))
    except (BATCH.BatchError, BATCH.LIFECYCLE.LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if persisted:
            raise UpgradeError("batch-interrupted", f"apply stopped after its journal was saved ({exc}); " + recover_hint(plan.vault, config, plan.target, confirm)) from exc
        raise
    return result_of("apply", confirm, batch, len(plan.operations))


def recover(vault: Path, config: Path, target: str, confirm: str) -> dict[str, Any]:
    journal = journal_for(vault, confirm)
    if journal is None:
        raise UpgradeError("no-batch", "no okf-upgrade batch was approved under this plan hash")
    if BATCH.rollback_started(journal):
        raise UpgradeError("batch-unfinished", f"batch {journal['batchId']} is being rolled back; " + unfinished_hint(vault, target, journal))
    batch = BATCH.recover(vault, journal["batchId"], config)
    return result_of("recover", confirm, batch)


# -- command line ---------------------------------------------------------------------

def main(argv: list[str], *, config_path: Callable[[str | None], Path], resolve_vault: Callable[..., Path | None],
         load_config: Callable[[Path], tuple[Any, str | None]]) -> int:
    class Parser(argparse.ArgumentParser):
        def error(self, message: str) -> None:
            if "--json" in argv:
                print(json.dumps({"code": "invalid-arguments", "error": message}, ensure_ascii=False))
                raise SystemExit(2)
            super().error(message)

    parser = Parser(prog="obsidian-second-brain okf-upgrade", description=__doc__.split("\n\n")[0])
    parser.add_argument("--vault", help="explicit vault root; overrides OBSIDIAN_VAULT_PATH and config")
    parser.add_argument("--config", help="config JSON path (default: OBSIDIAN_AGENT_CONFIG or the standard user config)")
    parser.add_argument("--to", required=True, choices=sorted(STEPS_BY_TARGET), help="target OKF version")
    parser.add_argument("--plan", action="store_true", help="print the plan and its planHash; writes nothing")
    parser.add_argument("--apply", action="store_true", help="apply the plan confirmed by --confirm")
    parser.add_argument("--recover", action="store_true", help="resume the interrupted apply confirmed by --confirm")
    parser.add_argument("--confirm", help="exact plan hash shown by --plan")
    parser.add_argument("--mapping", help="mapping JSON: status, keepOriginalAs, supersededBy, renameKeys")
    parser.add_argument("--steps", help="comma-separated steps: status, sources, timestamps, x-keys, legacy-updated, version (default status,sources,timestamps)")
    parser.add_argument("--assume-offset", help="timestamps: offset (Z or +hh:mm) to append to date-times that have none")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args(argv)
    modes = [name for name in ("plan", "apply", "recover") if getattr(args, name)]
    if len(modes) > 1:
        parser.error("--plan, --apply and --recover are mutually exclusive")
    if bool(args.confirm) != bool(args.apply or args.recover):
        parser.error("--apply and --recover require --confirm <planHash>, and --confirm requires one of them")
    planning = args.plan or args.apply
    if not planning and (args.mapping or args.steps or args.assume_offset):
        parser.error("--mapping, --steps and --assume-offset require --plan or --apply")
    if args.assume_offset and not EDITS.OFFSET_RE.fullmatch(args.assume_offset):
        parser.error("--assume-offset must be Z or a ±hh:mm offset")

    def fail(code: str, message: str) -> int:
        if args.json:
            print(json.dumps({"code": code, "error": message}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"obsidian-second-brain: {message}", file=sys.stderr)
        return 1

    try:
        config_file = config_path(args.config)
        config, error = load_config(config_file)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise UpgradeError("no-vault", "no vault selected; pass --vault")
        if not (vault / "wiki").is_dir() or (vault / "wiki").is_symlink():
            raise UpgradeError("no-wiki", f"no wiki directory under {vault}")
        if modes and error:
            raise UpgradeError("invalid-config", f"invalid selected integration config: {error}")
        if not modes:
            report = build_report(vault, args.to)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            else:
                print_report(report)
            return 0
        if args.recover:
            output = recover(vault, config_file, args.to, args.confirm)
        elif args.apply and (earlier := earlier_batch(vault, args.to, args.confirm)):
            output = earlier
        else:
            plan = build_plan(vault, args.to, parse_steps(args.to, args.steps), load_mapping(args.mapping), args.assume_offset)
            command = command_for(vault, config_file, args.to)
            command += ["--steps", ",".join(plan.steps)] + (["--mapping", str(Path(args.mapping).resolve())] if args.mapping else []) + (
                [f"--assume-offset={args.assume_offset}"] if args.assume_offset else [])
            if args.apply:
                if plan.stopped:
                    raise UpgradeError("plan-stopped", "; ".join(stop["message"] for stop in plan.stopped))
                output = apply_plan(plan, config_file, args.confirm)
            else:
                seal(plan, config_file)
                output = public_plan(plan, "plan")
                if args.json:
                    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
                else:
                    print_plan(output, command)
                return 1 if plan.stopped else 0
        if args.json:
            print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        else:
            print(f"{output['mode'].capitalize()}: batch {output['batchId']} {output['phase']}"
                  + (" (already complete, nothing changed)" if output["noop"] else "") + f"; plan hash {output['planHash']}")
        return 0
    except UpgradeError as exc:
        return fail(exc.code, str(exc))
    except (BATCH.BatchError, BATCH.LIFECYCLE.LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
        return fail("command-error", str(exc))


if __name__ == "__main__":
    raise SystemExit("run through `obsidian-second-brain okf-upgrade`")
