"""Read-only guide through one source review: which step is next for one source file and one wiki page.

It joins the existing commands (capture, observe, page batch, baseline, source-check, source-history and
evidence-report) without merging them. Every step keeps its own inspect, its own plan hash and its own approval.
The guide applies nothing, approves nothing and stores nothing: each run derives the steps again from the ledger,
the batch journals and the current bytes, so a rejected or interrupted step is simply still open.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
import unicodedata
from typing import Any

from module_loading import load_source
import retrieval_policy

BATCH = load_source("source_review_batch", str(Path(__file__).with_name("wiki_batch.py")))
DRIFT = load_source("source_review_drift", str(Path(__file__).with_name("source_drift.py")))
# The same module instances as source-check, so that its reason codes recognize their errors.
BASELINES, LEDGER, READS = DRIFT.BASELINES, DRIFT.LEDGER, DRIFT.READS
# source_baselines loads its own wiki_batch, whose BatchError is another class; both are RuntimeError.
REFUSALS = (OSError, ValueError, RuntimeError)

CLI = Path(__file__).with_name("obsidian-second-brain.py")
MAX_LISTED = 10
NOTICE = ("A finished review records that this page was compared with these source bytes. It does not show that the page "
          "is true, and nothing here is approved or applied.")


class ReviewError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ReviewError("invalid-arguments", message)


def _step(name: str, state: str, reason: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"name": name, "state": state, "reason": reason, **extra}


def _journals(vault: Path) -> list[dict[str, Any]]:
    """Every batch journal. The write commands refuse an unreadable history, so the guide stops there too."""
    try:
        directory = BATCH.LIFECYCLE.secure_dir(BATCH._batches_path(vault), create=False)
    except FileNotFoundError:
        return []
    try:
        names = sorted(name for name in os.listdir(directory) if name != "writer.lock")
    finally:
        os.close(directory)
    if any(not name.endswith(".json") for name in names):
        raise BATCH.BatchError("batch history contains an unrecognized entry")
    return [BATCH._load_journal(vault, name[:-5]) for name in names]


def _source_hash(root: Path, locator: str) -> str:
    absolute = BASELINES._absolute_root(root)
    mapping = BASELINES._mapping_snapshot(absolute)
    digest = BASELINES._open_selected(absolute, BASELINES._relative_locator(locator), mapping)
    BASELINES._assert_mapping(mapping)
    return digest


def _page_hash(vault: Path, page: str) -> str | None:
    """SHA-256 of the current page, or None when it does not exist yet."""
    try:
        raw, digest = READS.read_snapshot(vault, page)
    except (OSError, ValueError) as exc:
        if DRIFT._reason(exc) == "missing":
            return None
        raise ReviewError("invalid-page", f"the page cannot be read safely: {exc}") from exc
    if not retrieval_policy.readable(raw.decode("utf-8", errors="replace")):
        raise ReviewError("page-withdrawn", "the page is withdrawn from retrieval; the user decides whether to review it")
    return digest


def guide(vault: Path, config: Path, root_id: str, root: Path, asset_id: str, locator: str, page: str,
          page_batch: str | None = None) -> dict[str, Any]:
    vault = Path(vault).resolve(strict=True)
    LEDGER.make_asset(asset_id, root_id, locator)  # refuses invalid identities before anything is read
    if not LEDGER._validate_page_path(page) or page.casefold().startswith("wiki/meta/evidence/"):
        raise ReviewError("invalid-page", "--page must be the canonical path of a page under wiki/, outside wiki/meta/evidence/")

    def command(name: str, *arguments: str) -> list[str]:
        return [sys.executable, str(CLI), name, *arguments, "--vault", str(vault), "--config", str(config), "--json"]

    page_hash = _page_hash(vault, page)
    if page_hash is None and unicodedata.normalize("NFC", page) != page:
        raise ReviewError("invalid-page", "the name of a new page must be in NFC form")
    result: dict[str, Any] = {"operation": "source-review", "schemaVersion": 1, "rootId": root_id, "assetId": asset_id,
                              "locator": locator, "page": page, "status": "blocked", "next": None, "steps": [], "notice": NOTICE}
    steps = result["steps"]
    try:
        content_hash = _source_hash(root, locator)
    except (OSError, ValueError) as exc:
        reason = DRIFT._reason(exc)
        steps.append(_step("source", "blocked", reason if reason != "inspection-failed" else "source-refused"))
        return {**result, "next": "source"}

    # 1. The write commands refuse an unusable ledger or history, and other work while a batch is unfinished.
    try:
        records = {key: value for key, (value, _raw) in BASELINES._ledger_records(vault).items()}
    except REFUSALS as exc:
        steps.append(_step("ledger", "blocked", "evidence-ledger-invalid", detail=str(exc)))
        return {**result, "next": "ledger"}
    try:
        journals = _journals(vault)
    except REFUSALS as exc:
        steps.append(_step("recover", "blocked", "batch-history-unreadable", detail=str(exc)))
        return {**result, "next": "recover"}
    if unfinished := [item for item in journals if item["phase"] not in {"complete", "rolled-back"}]:
        steps.append(_step("recover", "blocked", "unfinished-batch", batches=[
            {"batchId": item["batchId"], "authority": item["authority"], "phase": item["phase"],
             # Recovery refuses a batch whose rollback has started; that one can only be rolled back.
             "argv": command("batch-rollback" if item["phase"] == "rollback-conflict"
                             or any(entry["state"] == "rolled-back" for entry in item["entries"]) else "batch-recover",
                             "--batch-id", item["batchId"])}
            for item in unfinished[:MAX_LISTED]]))
        return {**result, "next": "recover"}

    steps.append(_step("capture", "available", None, optional=True, writes=".raw/agent-captures/",
                       argv=command("capture-inspect", "--source", str(root / locator), *(["--page", page] if page_hash else []))))

    # 2. Observe these exact bytes.
    asset = records.get(asset_id)
    if asset is not None and asset["kind"] == "asset" and asset["rootId"] != root_id:
        steps.append(_step("observe", "blocked", "asset-belongs-to-another-root"))
        return {**result, "next": "observe"}
    moved = asset is not None and asset["locator"] != locator
    observations = sorted((item for item in records.values() if item["kind"] == "observation" and item["assetId"] == asset_id
                           and item["contentHash"] == content_hash and item["locator"] == locator),
                          key=lambda item: (item["observedAt"], item["id"]))
    observed = None if moved or not observations else observations[-1]
    if observed is not None:
        steps.append(_step("observe", "done", None, observationId=observed["id"], observedAt=observed["observedAt"]))
    else:
        steps.append(_step(
            "observe", "next", "locator-moved" if moved else "source-changed" if asset is not None else "not-observed",
            writes="wiki/meta/evidence/", approval="observe-apply with the planHash of this inspect",
            selection={"version": 1, "rootId": root_id, "assetId": asset_id, "locator": locator, "observedAt": None},
            fill={"observedAt": "the time you inspect the source, with a time zone"},
            **({"confirm": "The asset is recorded at another path. Keep --allow-move only if the user confirms that this is the same source."}
               if moved else {}),
            argv=command("observe-inspect", "--selection", "SELECTION_FILE", "--source-root", str(root),
                         *(["--allow-move"] if moved else []))))

    # 3. A completed page batch is the receipt that the page was reviewed. A journal records neither its time nor its
    # reason, so the guide never decides that a batch belongs to this source: the reviewer names it with --page-batch.
    # An already recorded batch stays selectable, because republishing unchanged text returns that same batch.
    baseline = records.get(LEDGER._identity_id("baseline-", [page, asset_id]))
    latest = baseline["history"][-1] if baseline else None
    reconciled = bool(observed and latest and page_hash and latest["contentHash"] == content_hash
                      and latest["pageHash"] == "sha256:" + page_hash)
    recorded: dict[str, set[str]] = {}
    for record in records.values():
        if record["kind"] == "baseline" and record["page"] == page:
            for entry in record["history"]:
                recorded.setdefault(entry["pageBatchId"], set()).add(entry["observationId"])
    receipts = [{"pageBatchId": item["batchId"], "outcome": "no-change" if entry["beforeHash"] == entry["afterHash"] else "updated",
                 "recordedFor": sorted(recorded.get(item["batchId"], ()))}
                for item in journals if item["phase"] == "complete" and item["authority"] == "wiki-page"
                for entry in item["entries"] if entry["path"] == page and page_hash and entry["afterHash"] == page_hash]
    receipts.sort(key=lambda item: (bool(item["recordedFor"]), item["pageBatchId"]))
    confirmed = next((item for item in receipts if item["pageBatchId"] == page_batch), None)
    if page_batch is not None and confirmed is None:
        raise ReviewError("page-batch-not-usable", "--page-batch is not a completed batch that published the current text of this page")
    if reconciled:
        steps += [_step("page", "done", None, pageBatchId=latest["pageBatchId"], outcome=latest["outcome"]),
                  _step("baseline", "done", None, reconciledAt=latest["reconciledAt"])]
    elif observed is None:
        steps += [_step("page", "waiting", "needs-observation"), _step("baseline", "waiting", "needs-observation")]
    elif confirmed is not None:
        steps += [_step("page", "done", "confirmed-by-reviewer", pageBatchId=confirmed["pageBatchId"], outcome=confirmed["outcome"]),
                  _step("baseline", "next", "not-reconciled", writes="wiki/meta/evidence/",
                        approval="baseline-apply with the planHash of this inspect",
                        selection={"version": 1, "reconciliations": [{
                            "page": page, "observationId": observed["id"], "pageBatchId": confirmed["pageBatchId"],
                            "outcome": confirmed["outcome"], "reconciledAt": None}]},
                        fill={"reconciledAt": "the time of your review, with a time zone"},
                        argv=command("baseline-inspect", "--selection", "SELECTION_FILE"))]
    else:
        reason = ("page-missing" if page_hash is None else "not-reviewed" if latest is None else
                  "page-changed-since-review" if latest["contentHash"] == content_hash else "source-changed-since-review")
        steps += [_step("page", "next", reason, writes=page, approval="batch-apply with the planHash of this inspect, authority wiki-page",
                        bundle={"version": 1, "operations": [{"path": page, "expectedHash": page_hash, "content": None}]},
                        fill={"content": "the full page text after your review; the unchanged text if no edit is needed"},
                        argv=command("batch-inspect", "--bundle", "BUNDLE_FILE", "--authority", "wiki-page"),
                        candidates=receipts[:MAX_LISTED], candidateCount=len(receipts),
                        confirm="Compare the page with the current source first. Then run this guide again with --page-batch and the batchId "
                                "that batch-apply returned, or a listed batch only if it was made after that comparison."),
                  _step("baseline", "waiting", "needs-page-batch")]

    # 4. Read-only reports, for after the review.
    if observed is None:
        steps += [_step(name, "waiting", "needs-observation") for name in ("source-check", "source-history", "evidence-report")]
    else:
        steps += [_step("source-check", "available", argv=command("source-check", "--root-id", root_id, "--source-root", str(root))),
                  _step("source-history", "available" if observed.get("gitContext", {}).get("head") else "unavailable",
                        None if observed.get("gitContext", {}).get("head") else "no-commit-recorded",
                        argv=command("source-history", "--observation-id", observed["id"], "--source-root", str(root))),
                  _step("evidence-report", "available", argv=command("evidence-report"))]
    pending = next((step["name"] for step in steps if step["state"] == "next"), None)
    return {**result, "status": "needs-action" if pending else "reconciled", "next": pending}


def _print(result: dict[str, Any]) -> None:
    print(f"Source review: {result['assetId']} ({result['locator']}) for {result['page']}: {result['status']}")
    for step in result["steps"]:
        print(f"  {step['state']:11} {step['name']}" + (f" ({step['reason']})" if step["reason"] else "")
              + (" optional" if step.get("optional") else ""))
    for step in result["steps"]:
        if step["state"] not in {"next", "blocked"}:
            continue
        print(f"\n{step['name']}:")
        if "detail" in step:
            print(f"  {step['detail']}")
        if "confirm" in step:
            print(f"  Confirm: {step['confirm']}")
        for item in step.get("candidates", []):
            print(f"    {item['pageBatchId']} ({item['outcome']}"
                  + (", already recorded for an earlier comparison" if item["recordedFor"] else "") + ")")
        for name in ("selection", "bundle"):
            if name in step:
                print(f"  {name.upper()}_FILE: {json.dumps(step[name], ensure_ascii=False)}")
        for name, text in step.get("fill", {}).items():
            print(f"  Fill in {name}: {text}")
        for argv in [step["argv"]] if step.get("argv") else [item["argv"] for item in step.get("batches", [])]:
            print(f"  Run: {shlex.join(argv)}")
        if "approval" in step:
            print(f"  After the user approves: {step['approval']}")
    print(f"\n{result['notice']}")


def main(argv: list[str], *, config_path: Any, resolve_vault: Any, load_config: Any, state_agreement: Any) -> int:
    parser = Parser(prog="obsidian-second-brain source-review", description=__doc__,
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vault")
    parser.add_argument("--config")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--root-id", required=True, help="portable name of the source root")
    parser.add_argument("--source-root", required=True, help="absolute path of that root for this run only")
    parser.add_argument("--asset-id", required=True, help="portable ID of the source, starting with asset-")
    parser.add_argument("--locator", required=True, help="path of the source file relative to the root")
    parser.add_argument("--page", required=True, help="wiki page to review, for example wiki/topic.md")
    parser.add_argument("--page-batch", help="ID of the completed page batch in which you compared the page with the current source")
    try:
        args = parser.parse_args(argv)
        config_file = config_path(args.config)
        config, error = load_config(config_file)
        if error:
            raise ReviewError("invalid-config", "invalid selected integration config: " + error)
        vault = resolve_vault(args.vault, config)
        if vault is None:
            raise ReviewError("no-vault", "no vault selected; pass --vault")
        if disagreement := state_agreement(config, vault):
            raise ReviewError(disagreement.partition(":")[0], disagreement)  # every step it could name would refuse
        root = Path(args.source_root)
        if not root.is_absolute():
            raise ReviewError("invalid-arguments", "--source-root must be an absolute path")
        result = guide(vault, config_file, args.root_id, root, args.asset_id, args.locator, args.page, args.page_batch)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            _print(result)
        return 0
    except REFUSALS as exc:
        code = getattr(exc, "code", None) or "source-review-error"
        if "--json" in argv:
            print(json.dumps({"code": code, "error": str(exc)}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"obsidian-second-brain: {exc}", file=sys.stderr)
        return 1
