#!/usr/bin/env python3
"""Bounded bridge for Pi's five native read-only wiki tools and the MCP server's extra tools.

Only MCP uses the others. `recall` and the batch operations take their parameters as JSON on stdin (not argv). The
batch operations are wiki-page authority only and run the same wiki_batch.py code path as the CLI. `report` runs the
CLI's own read-only report commands.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from typing import Any

try:
    from module_loading import load_source

    cli = load_source("pi_wiki_cli", str(Path(__file__).with_name("obsidian-second-brain.py")))
    CLI_LOAD_ERROR: str | None = None
except Exception as exc:
    cli = None
    CLI_LOAD_ERROR = getattr(exc, "name", None) or "required package module"

RESUME_OPERATIONS = {"batch-recover", "batch-rollback"}  # continue a saved journal, named by planHash or batchId
BATCH_OPERATIONS = {"batch-inspect", "batch-apply"} | RESUME_OPERATIONS
STDIN_OPERATIONS = BATCH_OPERATIONS | {"recall"}
OPERATIONS = {"search", "outline", "read", "catalog", "doctor", "recall", "report"} | BATCH_OPERATIONS
# Report kind -> (CLI command, parameters it accepts as options of the same name in kebab case).
REPORTS = {
    "maintenance": (["maintenance"], {"page", "scope", "type", "severity", "limit", "offset", "expectedSnapshot"}),
    "evidence-identity": (["evidence", "identity"], {"page", "pageId"}),
    "evidence-impact": (["evidence", "impact"], {"page", "pageId", "source", "depth", "limit"}),
    "evidence-trace": (["evidence", "trace"], {"claim", "limit"}),
    "evidence-explain": (["evidence", "explain"], {"page", "pageId", "limit"}),
    "evidence-neighbors": (["evidence", "neighbors"], {"page", "pageId", "depth", "direction", "edgeKinds", "limit"}),
    "evidence-premises": (["evidence", "premises"], {"page", "pageId", "limit"}),
    "checkpoints": (["changes", "list"], set()),
    "changes": (["changes", "since"], {"name", "limit", "offset", "expectedSnapshot"}),
}
REPORT_LIMIT = 10  # default page size, as for the other tools; the CLI's evidence reports default to 50
# Transport limits for batch parameters. The serialized `operations` cap sits below the 256 KiB stdin/MCP-message limit
# (JSON framing and escaping differences) and, with the bounded review summary, below the launcher's 64 KiB result cap.
MAX_BATCH_BYTES = 48 * 1024
MAX_BATCH_STDIN = 256 * 1024
MAX_TOOL_STDOUT = 256 * 1024
MAX_BATCH_OPERATIONS = 20
MAX_REVIEW_BYTES = 56 * 1024
JOURNAL_PERSISTED = "osb-journal-persisted"  # stderr marker: the launcher stops its 30 s deadline once an apply is recoverable
PARAMETERS = {
    "batch-inspect": {"operations"},
    "batch-apply": {"operations", "planHash"},
    "batch-recover": {"planHash", "batchId"},
    "batch-rollback": {"planHash", "batchId"},
    "recall": {"prompt", "vault"},
    "report": {"kind", "vault"}.union(*(names for _, names in REPORTS.values())),
    "search": {"query", "vault", "limit", "hybrid", "ollamaUrl", "ollamaModel", "timeout", "filters"},
    "outline": {"page", "vault", "expectedHash", "limit", "offset"},
    "catalog": {"vault", "prefix", "limit", "offset", "expectedSnapshot"},
    "read": {"page", "vault", "expectedHash", "section", "start", "end", "view", "maxChars", "cursor"},
    "doctor": {"vault"},
}


def validate_batch(operation: str, params: dict[str, Any]) -> None:
    if operation not in RESUME_OPERATIONS:
        operations = params.get("operations")
        if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_BATCH_OPERATIONS:
            raise ValueError(f"operations must be a list of 1–{MAX_BATCH_OPERATIONS} entries")
        for item in operations:
            if (not isinstance(item, dict) or set(item) != {"path", "expectedHash", "content"}
                    or not isinstance(item["path"], str) or not 1 <= len(item["path"]) <= 1024
                    or not isinstance(item["content"], str)
                    or not (item["expectedHash"] is None or (isinstance(item["expectedHash"], str) and re.fullmatch(r"[0-9a-f]{64}", item["expectedHash"])))):
                raise ValueError("each operation must contain exactly path, expectedHash (64 lowercase hex or null) and content")
        if len(json.dumps(operations, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_BATCH_BYTES:
            raise ValueError(f"operations exceed the {MAX_BATCH_BYTES // 1024} KiB bundle limit; split the change into several batches")
    plan_hash = params.get("planHash")
    if (operation == "batch-apply" or (operation in RESUME_OPERATIONS and "batchId" not in params)) and plan_hash is None:
        raise ValueError("planHash is required")
    if plan_hash is not None and (not isinstance(plan_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_hash)):
        raise ValueError("planHash must be 64 lowercase hexadecimal characters")
    if operation in RESUME_OPERATIONS:
        if ("planHash" in params) == ("batchId" in params):
            raise ValueError("provide exactly one of planHash or batchId")
        if "batchId" in params and (not isinstance(params["batchId"], str) or not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", params["batchId"])):
            raise ValueError("batchId must be a lowercase UUID")


def validate_report(params: dict[str, Any]) -> None:
    """Types and names only: the report command validates the values, as it does for the CLI."""
    kind = params.get("kind")
    if not isinstance(kind, str) or kind not in REPORTS:
        raise ValueError(f"kind must be one of {', '.join(REPORTS)}")
    unsupported = params.keys() - REPORTS[kind][1] - {"kind", "vault"}
    if unsupported:
        raise ValueError(f"{kind} does not accept {', '.join(sorted(unsupported))}")
    for key, value in params.items():
        if key in {"limit", "offset", "depth"}:
            if type(value) is not int:
                raise ValueError(f"{key} must be an integer")
        elif key == "edgeKinds":
            if not isinstance(value, list) or not 1 <= len(value) <= 4 or not all(isinstance(item, str) for item in value):
                raise ValueError("edgeKinds must be a list of 1–4 names")
        elif not isinstance(value, str) or not 1 <= len(value) <= 4096:
            raise ValueError(f"{key} must contain 1–4096 characters")


def validate(operation: str, params: dict[str, Any]) -> None:
    extra = params.keys() - PARAMETERS[operation]
    if extra:
        raise ValueError("unsupported tool parameter")
    if operation in BATCH_OPERATIONS:
        return validate_batch(operation, params)
    if "vault" in params and params["vault"] is not None and (not isinstance(params["vault"], str) or len(params["vault"]) > 4096 or not os.path.isabs(params["vault"])):
        raise ValueError("vault must be an absolute path")
    if operation == "report":
        return validate_report(params)
    if operation == "recall" and (not isinstance(params.get("prompt"), str) or not params["prompt"].strip()
                                  or len(params["prompt"]) > cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS):
        raise ValueError(f"prompt must contain 1–{cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS} characters")
    if operation in {"outline", "read"}:
        page = params.get("page")
        if not isinstance(page, str) or len(page) > 1024:
            raise ValueError("page must be a canonical wiki-relative Markdown path")
    if operation == "search":
        if "filters" in params:
            if not isinstance(params["filters"], dict):
                raise ValueError("filters must be an object")
            cli.retrieval_filters.validate(params["filters"])
        if not isinstance(params.get("query"), str) or not 1 <= len(params["query"]) <= cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS:
            raise ValueError(f"query must contain 1–{cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS} characters")
        if "hybrid" in params and type(params["hybrid"]) is not bool:
            raise ValueError("hybrid must be boolean")
        if type(params.get("limit", 10)) is not int or not 1 <= params.get("limit", 10) <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(params.get("timeout", 8.0)) not in {int, float} or not 0.1 <= params.get("timeout", 8.0) <= 20:
            raise ValueError("timeout must be between 0.1 and 20 seconds")
        for key, maximum in (("ollamaUrl", 300), ("ollamaModel", 200)):
            if key in params and (not isinstance(params[key], str) or not 1 <= len(params[key]) <= maximum):
                raise ValueError(f"{key} has invalid length")
    if operation == "catalog":
        if "prefix" in params and (not isinstance(params["prefix"], str) or not 1 <= len(params["prefix"]) <= 1024):
            raise ValueError("prefix must be a wiki-relative directory path")
        if "expectedSnapshot" in params and (not isinstance(params["expectedSnapshot"], str) or not re.fullmatch(r"[0-9a-f]{64}", params["expectedSnapshot"])):
            raise ValueError("expectedSnapshot must be 64 lowercase hexadecimal characters")
        if type(params.get("limit", 10)) is not int or not 1 <= params.get("limit", 10) <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(params.get("offset", 0)) is not int or not 0 <= params.get("offset", 0) <= 10000:
            raise ValueError("offset is out of bounds")
    if operation == "outline":
        if "expectedHash" in params and (not isinstance(params["expectedHash"], str) or not re.fullmatch(r"[0-9a-f]{64}", params["expectedHash"])):
            raise ValueError("expectedHash must be 64 lowercase hexadecimal characters")
        if type(params.get("limit", 10)) is not int or not 1 <= params.get("limit", 10) <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(params.get("offset", 0)) is not int or not 0 <= params.get("offset", 0) <= 1_000_000:
            raise ValueError("offset is out of bounds")
    if operation == "read":
        if not isinstance(params.get("expectedHash"), str) or not re.fullmatch(r"[0-9a-f]{64}", params["expectedHash"]):
            raise ValueError("expectedHash must be 64 lowercase hexadecimal characters")
        if "section" in params and (not isinstance(params["section"], str) or not 1 <= len(params["section"]) <= 200):
            raise ValueError("section is invalid")
        for key in ("start", "end", "cursor"):
            if key in params and (type(params[key]) is not int or not 0 <= params[key] <= 100_000_000):
                raise ValueError(f"{key} is out of bounds")
        if params.get("view", "raw") not in {"raw", "current"}:
            raise ValueError("view must be raw or current")
        if type(params.get("maxChars", 12000)) is not int or not 1 <= params.get("maxChars", 12000) <= 12000:
            raise ValueError("maxChars must be between 1 and 12000")


def fail(operation: str, code: str, message: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"operation": operation, "ok": False, "code": code[:64], "message": message[:1000]}
    if payload is not None:
        result["payload"] = payload
    return result


def valid_envelope(operation: str, result: Any) -> bool:
    if not isinstance(result, dict) or result.get("operation") != operation or type(result.get("ok")) is not bool:
        return False
    if result.keys() - {"operation", "ok", "payload", "code", "message"}:
        return False
    if "payload" in result and not isinstance(result["payload"], dict):
        return False
    if "code" in result and (not isinstance(result["code"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", result["code"])):
        return False
    if "message" in result and (not isinstance(result["message"], str) or len(result["message"]) > 1000):
        return False
    try:
        json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def selected_vault(params: dict[str, Any], config: dict[str, Any] | None) -> Path | None:
    explicit = params.get("vault")
    if explicit is not None:
        if not isinstance(explicit, str) or not os.path.isabs(explicit):
            raise ValueError("vault must be an absolute path")
    return cli.resolve_vault(explicit, config)


def run_report(vault: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Run the CLI's own report command, so its validation, limits and page policies stay the only ones."""
    command, accepted = REPORTS[params["kind"]]
    options = {name: params[name] for name in accepted if name in params}
    if "limit" in accepted:
        options.setdefault("limit", REPORT_LIMIT)
    # `--name=value` keeps a value that starts with a dash from being read as an option.
    argv = [*command[1:], "--json", f"--vault={vault}"]
    for name, value in options.items():
        flag = "kind" if name == "edgeKinds" else re.sub(r"[A-Z]", lambda match: "-" + match[0].lower(), name)
        argv += [f"--{flag}={item}" for item in (value if isinstance(value, list) else [value])]
    # maintenance already leaves out excluded pages for every caller; the other two name more to the owner.
    extra: dict[str, Any] = {} if command[0] == "maintenance" else {"visible_only": True}
    if command[0] == "changes":
        extra["state_agreement"] = cli.state_agreement
    module = load_source(f"pi_wiki_{command[0]}", str(Path(__file__).with_name(
        {"maintenance": "maintenance.py", "evidence": "wiki_evidence.py", "changes": "wiki_changes.py"}[command[0]])))
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            status = module.main(argv, config_path=cli.config_path, resolve_vault=cli.resolve_vault,
                                 load_config=cli.load_config, **extra)
    except SystemExit as exc:  # argparse refused a value
        raise ValueError(f"invalid {params['kind']} parameters") from exc
    payload = json.loads(output.getvalue())
    if status:
        return fail("report", payload.get("code", "report-refused"), str(payload.get("error", "report failed")))
    return {"operation": "report", "ok": True, "payload": {"kind": params["kind"], "report": payload}}


def run_recall(vault: Path, prompt: str, config: dict[str, Any] | None) -> dict[str, Any]:
    """The prompt hook's recall, on request. `features.autoRecall.enabled` only controls the automatic one."""
    recall = load_source("pi_wiki_recall", str(Path(__file__).with_name("auto_recall.py")))
    settings = recall.auto_recall_settings(config)
    if not settings["valid"]:
        return fail("recall", "invalid-config", settings["error"])
    outcome: dict[str, Any] = {}
    text = recall.recall(vault, prompt, settings["maxResults"], settings["tokenBudget"],
                         hybrid_config=recall._hybrid_config(config, settings), outcome=outcome, compact=settings["compact"])
    return {"operation": "recall", "ok": True, "payload": {"recall": text, "status": outcome["status"]}}


def run(operation: str, params: dict[str, Any], client: str = "pi") -> dict[str, Any]:
    if cli.profile_name():
        cli.config_path(None)  # a refused profile selection fails every tool, also one that names its vault
    explicit_read_vault = operation in {"read", "outline", "catalog"} and params.get("vault") is not None
    if explicit_read_vault:
        config_file, config, config_error = None, None, None
    else:
        config_file = cli.config_path(None)
        config, config_error = cli.load_config(config_file)
    if operation == "doctor":
        if params.get("vault") is not None and (not isinstance(params["vault"], str) or not os.path.isabs(params["vault"])):
            raise ValueError("vault must be an absolute path")
        vault = selected_vault(params, config)
        payload = cli.doctor(config_file, config, config_error, vault, client=client)
        return {"operation": operation, "ok": config_error is None, "payload": payload,
                **({"code": "invalid-config", "message": "Selected integration config is invalid; see payload.config.error"} if config_error else {})}
    if config_file is not None and params.get("vault") is None and not os.environ.get("OBSIDIAN_VAULT_PATH", "").strip() and config_error:
        return fail(operation, "invalid-config", "Selected integration config is invalid", {"config": {"path": str(config_file), "error": config_error}})
    vault = selected_vault(params, config)
    if vault is None:
        return fail(operation, "no-vault", "No vault selected; provide an absolute vault or select one in configuration")
    if operation == "report":
        return run_report(vault, params)
    if operation == "recall":
        return run_recall(vault, params["prompt"], None if config_error else config)
    if operation == "search":
        query = params["query"]
        if len(query) > cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS:
            return fail(operation, "invalid-query", f"query exceeds {cli.RETRIEVAL_MODULE.MAX_QUERY_CHARS} characters")
        # features.semantic supplies the defaults (hybrid when enabled, model, URL, timeout, profile); a per-call value wins.
        effective_timeout = min(params.get("timeout", cli.semantic_settings(None if config_error else config)["queryTimeout"]), 20)
        payload = cli.search(vault, query, params.get("limit", 10), params.get("hybrid"),
                             params.get("ollamaUrl"), params.get("ollamaModel"), effective_timeout,
                             None if config_error else config, deadline_alarm=True, filters=params.get("filters"))
        if payload.get("filterError"):
            return fail(operation, "filter-unavailable", payload["reason"], payload)
        return {"operation": operation, "ok": True, "payload": payload}
    if operation == "catalog":
        module = load_source("pi_wiki_catalog", str(Path(__file__).with_name("wiki_catalog.py")))
        try:
            payload = module.catalog(vault, prefix=params.get("prefix", "wiki"), limit=params.get("limit", 10),
                                     offset=params.get("offset", 0), expected_snapshot=params.get("expectedSnapshot"), visible_only=True)
        except module.CatalogError as exc:
            code = "catalog-changed" if isinstance(exc, module.CatalogChanged) else "catalog-limit" if isinstance(exc, module.CatalogLimit) else "invalid-catalog"
            return fail(operation, code, str(exc))
        return {"operation": operation, "ok": True, "payload": payload}
    reads = cli.READS_MODULE
    page = params["page"]
    if operation == "outline":
        payload = reads.outline_page(vault, page, expected_hash=params.get("expectedHash"),
                                     limit=params.get("limit", 10), offset=params.get("offset", 0))
    else:
        has_section = "section" in params
        has_span = "start" in params or "end" in params
        if has_section == has_span or (has_span and not ("start" in params and "end" in params)):
            raise ValueError("provide exactly one section or complete start/end range")
        payload = reads.read_page(vault, page, params["expectedHash"], section=params.get("section"),
                                  start=params.get("start"), end=params.get("end"), view=params.get("view", "raw"),
                                  max_chars=params.get("maxChars", 12000), cursor=params.get("cursor"))
    return {"operation": operation, "ok": True, "payload": payload}


def fit_review(review: dict[str, Any]) -> dict[str, Any]:
    """Drop diff excerpts, last path first, until the summary fits the result budget (hashes and sizes always stay)."""
    for item in reversed(review["operations"]):
        if len(json.dumps(review, ensure_ascii=False).encode("utf-8")) <= MAX_REVIEW_BYTES:
            break
        item.update({"diff": "", "diffTruncated": True})
    return review


def run_batch(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    """Reviewed batch operations on the configured vault only (no `vault` input), through wiki_batch.py."""
    config_file = cli.config_path(None)
    config, config_error = cli.load_config(config_file)
    if config_error:
        return fail(operation, "invalid-config", "Selected integration config is invalid", {"config": {"path": str(config_file), "error": config_error}})
    vault = cli.resolve_vault(None, config)
    if vault is None:
        return fail(operation, "no-vault", "No vault selected; select one in configuration or OBSIDIAN_VAULT_PATH")
    batch = load_source("pi_wiki_batch", str(Path(__file__).with_name("wiki_batch.py")))
    persisted = False

    def mark_persisted() -> None:
        nonlocal persisted
        persisted = True
        print(JOURNAL_PERSISTED, file=sys.stderr, flush=True)

    plan_hash = params.get("planHash")
    try:
        if operation in RESUME_OPERATIONS:
            rollback = operation == "batch-rollback"
            batch_id = params.get("batchId") or batch.batch_for_plan(
                vault, plan_hash, terminal=("complete", "rolled-back") if rollback else ("complete",))
            authority = batch._load_journal(vault, batch_id)["authority"]
            if authority != "wiki-page":
                return fail(operation, "authority-cli-only", f"Batch {batch_id} has {authority} authority; use the CLI {operation} for it")
            if rollback:
                payload = batch.rollback(vault, batch_id, config_file, on_locked=mark_persisted)
                if not payload["rolledBack"]:
                    return fail(operation, "rollback-conflict", "Some pages changed since the interrupted apply and were kept; "
                                "the user must decide what to do with them. The other pages were restored.", payload)
            else:
                payload = batch.recover(vault, batch_id, config_file, on_locked=mark_persisted)
        else:
            bundle = {"version": 1, "operations": params["operations"]}
            if operation == "batch-inspect":
                payload = fit_review(batch.review(vault, bundle, config_file))
            else:
                payload = batch.apply(vault, bundle, config_file, plan_hash, "wiki-page", on_persisted=mark_persisted)
    except (batch.BatchError, batch.LIFECYCLE.LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if operation == "batch-apply" and persisted:
            return fail(operation, "batch-interrupted", f"Apply stopped after its journal was saved; call wiki_batch_recover with this planHash before retrying. Cause: {exc}", {"planHash": plan_hash})
        return fail(operation, "batch-refused", str(exc))
    return {"operation": operation, "ok": True, "payload": payload}


def main() -> int:
    requested = sys.argv[1] if len(sys.argv) > 1 else ""
    operation = requested if requested in OPERATIONS else "doctor"
    try:
        if requested not in OPERATIONS or len(sys.argv) != (2 if requested in STDIN_OPERATIONS else 3):
            result = fail(operation, "invalid-request", "Expected a supported operation and one JSON parameter object (batch operations and recall read it from stdin)")
        elif CLI_LOAD_ERROR:
            result = fail(operation, "dependency-missing", "A required Python package module could not be loaded")
        else:
            if operation in STDIN_OPERATIONS:
                raw = sys.stdin.buffer.read(MAX_BATCH_STDIN + 1)
                if len(raw) > MAX_BATCH_STDIN:
                    raise ValueError("parameters exceed the 256 KiB transport limit")
                params = json.loads(raw)
            else:
                params = json.loads(sys.argv[2])
            if not isinstance(params, dict):
                raise ValueError("tool parameters must be an object")
            validate(operation, params)
            result = run_batch(operation, params) if operation in BATCH_OPERATIONS else run(operation, params, client=os.environ.get("OSB_TOOL_CLIENT") if os.environ.get("OSB_TOOL_CLIENT") in {"mcp-read", "mcp-all"} else "pi")
    except ModuleNotFoundError as exc:
        missing = "markdown-it-py is missing; install the shipped requirements.txt" if exc.name in {"markdown_it", "mdurl"} else "A required Python dependency is missing"
        result = fail(operation, "dependency-missing", missing)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError) as exc:
        # CLI-owned diagnostics are concise; never serialize a traceback or stderr.
        code = {"SourceChanged": "source-changed", "PageWithdrawn": "page-withdrawn"}.get(type(exc).__name__, "invalid-request")
        result = fail(operation, code, str(exc))
    except Exception as exc:
        result = (fail(operation, exc.code, str(exc)) if isinstance(exc, cli.ProfileError)
                  else fail(operation, "internal-error", "Wiki operation failed without a safe diagnostic"))
    if not valid_envelope(operation, result):
        result = fail(operation, "invalid-result", "Wiki operation returned an invalid structured result")
    try:
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        encoded = json.dumps(fail(operation, "invalid-result", "Wiki operation returned non-JSON result data"), sort_keys=True)
    # The launcher must receive the envelope before it can apply its exact 64 KiB
    # JSON budget. Shed only optional search annotations before its stdout cap.
    if operation == "search" and result.get("ok") and isinstance(result.get("payload"), dict):
        results = result["payload"].get("results")
        if isinstance(results, list):
            for item in reversed(results):
                if len(encoded.encode("utf-8")) + 1 <= MAX_TOOL_STDOUT:
                    break
                if isinstance(item, dict) and "lifecycle" in item:
                    del item["lifecycle"]
                    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
