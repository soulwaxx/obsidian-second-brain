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
from typing import Any

from module_loading import load_source
import retrieval_policy

BASELINES = load_source("source_review_baselines", str(Path(__file__).with_name("source_baselines.py")))
BATCH = load_source("source_review_batch", str(Path(__file__).with_name("wiki_batch.py")))
CAPTURE = load_source("source_review_capture", str(Path(__file__).with_name("local_capture.py")))
DRIFT = load_source("source_review_drift", str(Path(__file__).with_name("source_drift.py")))
LEDGER, READS = DRIFT.LEDGER, DRIFT.READS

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


def _capture_step(vault: Path, config: Path, source: Path, page: str | None, argv: list[str]) -> dict[str, Any]:
    """Optional: what an exact-byte capture would report. It is never required and never the next step."""
    extra = {"optional": True, "writes": ".raw/agent-captures/", "argv": argv}
    try:
        submission = CAPTURE.inspect(vault, [source], config, [page] if page else [])["sources"][0]["submission"]
    except (OSError, ValueError, RuntimeError, ModuleNotFoundError):
        # Not UTF-8 text, too large, or no verified capture history. The review does not need a capture.
        return _step("capture", "unavailable", "source-or-history-not-capturable", **{**extra, "argv": None})
    return _step("capture", "done" if submission == "identical" else "available", submission, **extra)


def guide(vault: Path, config: Path, root_id: str, root: Path, asset_id: str, locator: str, page: str) -> dict[str, Any]:
    vault = Path(vault).resolve(strict=True)
    LEDGER.make_asset(asset_id, root_id, locator)  # refuses invalid identities before anything is read
    if not LEDGER._validate_page_path(page):
        raise ReviewError("invalid-page", "--page must be a canonical path of a page under wiki/")

    def command(name: str, *arguments: str) -> list[str]:
        return [sys.executable, str(CLI), name, *arguments, "--vault", str(vault), "--config", str(config), "--json"]

    page_hash = _page_hash(vault, page)
    result: dict[str, Any] = {"operation": "source-review", "schemaVersion": 1, "rootId": root_id, "assetId": asset_id,
                              "locator": locator, "page": page, "status": "blocked", "next": None, "steps": [], "notice": NOTICE}
    steps = result["steps"]
    try:
        content_hash = _source_hash(root, locator)
    except (OSError, ValueError) as exc:
        reason = DRIFT._reason(exc)
        steps.append(_step("source", "blocked", reason if reason != "inspection-failed" else "source-refused"))
        return {**result, "next": "source"}

    # 1. Nothing else may proceed while a batch for this page or this source is unfinished.
    try:
        records = {key: value for key, (value, _raw) in BASELINES._ledger_records(vault).items()}
    except (OSError, ValueError, BATCH.BatchError):
        steps.append(_step("ledger", "blocked", "evidence-ledger-invalid", argv=command(
            "source-check", "--root-id", root_id, "--source-root", str(root))))
        return {**result, "next": "ledger"}
    source_id = LEDGER.source_identity(BASELINES._portable_source_locator(root_id, locator), content_hash)
    try:
        journals = _journals(vault)
        unfinished = [item for item in journals if item["phase"] not in {"complete", "rolled-back"} and (
            any(entry["path"] == page for entry in item["entries"]) if item["authority"] == "wiki-page" else
            item["authority"] == "wiki-ledger"
            and {asset_id, source_id} & BATCH._ledger_dependency_ids(vault, item["bundle"]["operations"]))]
    except (OSError, ValueError, TypeError, BATCH.BatchError):
        steps.append(_step("recover", "blocked", "batch-history-unreadable"))
        return {**result, "next": "recover"}
    if unfinished:
        steps.append(_step("recover", "blocked", "unfinished-batch", batches=[
            {"batchId": item["batchId"], "authority": item["authority"],
             "argv": command("batch-recover", "--batch-id", item["batchId"])} for item in unfinished[:MAX_LISTED]]))
        return {**result, "next": "recover"}

    steps.append(_capture_step(vault, config, root / locator, page if page_hash else None, command(
        "capture-inspect", "--source", str(root / locator), *(["--page", page] if page_hash else []))))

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

    # 3. A completed page batch is the receipt that the page was reviewed. Journals have no time, so the guide
    # can only offer the batches that published the current bytes; the reviewer confirms which one it was.
    baseline = records.get(LEDGER._identity_id("baseline-", [page, asset_id]))
    history = baseline["history"] if baseline else []
    latest = history[-1] if history else None
    current_page = "sha256:" + page_hash if page_hash else None
    reconciled = bool(observed and latest and latest["contentHash"] == content_hash and latest["pageHash"] == current_page)
    used = {entry["pageBatchId"] for entry in history}
    receipts = [{"pageBatchId": item["batchId"], "outcome": "no-change" if entry["beforeHash"] == entry["afterHash"] else "updated"}
                for item in journals if item["phase"] == "complete" and item["authority"] == "wiki-page" and item["batchId"] not in used
                for entry in item["entries"] if entry["path"] == page and page_hash and entry["afterHash"] == page_hash]
    review_page = {
        "writes": page, "approval": "batch-apply with the planHash of this inspect, authority wiki-page",
        "bundle": {"version": 1, "operations": [{"path": page, "expectedHash": page_hash, "content": None}]},
        "fill": {"content": "the full page text after your review; the unchanged text if no edit is needed"},
        "argv": command("batch-inspect", "--bundle", "BUNDLE_FILE", "--authority", "wiki-page")}
    if reconciled:
        steps.append(_step("page", "done", None, pageBatchId=latest["pageBatchId"], outcome=latest["outcome"]))
        steps.append(_step("baseline", "done", None, reconciledAt=latest["reconciledAt"]))
    elif observed is None:
        steps += [_step("page", "waiting", "needs-observation"), _step("baseline", "waiting", "needs-observation")]
    elif not receipts:
        reason = ("page-missing" if page_hash is None else "page-changed-since-review" if latest and latest["contentHash"] == content_hash
                  else "source-changed-since-review" if latest else "not-reviewed")
        steps += [_step("page", "next", reason, **review_page), _step("baseline", "waiting", "needs-page-batch")]
    else:
        steps.append(_step("page", "confirm", "page-batch-not-yet-used", candidates=receipts[:MAX_LISTED], candidateCount=len(receipts),
                           confirm="Use one of these batches only if it was made after comparing the page with this source. "
                                   "Otherwise review the page and publish a new batch.", **review_page))
        only = receipts[0] if len(receipts) == 1 else {"pageBatchId": None, "outcome": None}
        steps.append(_step(
            "baseline", "next", "not-reconciled", writes="wiki/meta/evidence/",
            approval="baseline-apply with the planHash of this inspect",
            selection={"version": 1, "reconciliations": [{"page": page, "observationId": observed["id"], **only, "reconciledAt": None}]},
            fill={"reconciledAt": "the time of your review, with a time zone",
                  **({} if len(receipts) == 1 else {"pageBatchId": "the confirmed candidate", "outcome": "the outcome of that candidate"})},
            argv=command("baseline-inspect", "--selection", "SELECTION_FILE")))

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
        if step["state"] not in {"next", "confirm", "blocked"}:
            continue
        print(f"\n{step['name']}:")
        if "confirm" in step:
            print(f"  Confirm: {step['confirm']}")
        for item in step.get("candidates", []):
            print(f"    {item['pageBatchId']} ({item['outcome']})")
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
        result = guide(vault, config_file, args.root_id, root, args.asset_id, args.locator, args.page)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            _print(result)
        return 0
    except (OSError, ValueError, BATCH.BatchError) as exc:
        code = getattr(exc, "code", None) or "source-review-error"
        if "--json" in argv:
            print(json.dumps({"code": code, "error": str(exc)}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"obsidian-second-brain: {exc}", file=sys.stderr)
        return 1
