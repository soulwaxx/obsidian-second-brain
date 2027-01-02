#!/usr/bin/env python3
"""Search, read, check and set up an Obsidian second-brain vault; commands that write need a reviewed plan or an explicit request."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import shlex
import signal
import threading
from contextlib import contextmanager
import stat
import subprocess
import sys
import shutil
from typing import Any

from config_contract import (DEFAULT_PROFILE, EXTERNAL_SYNC_OWNERS, PROFILE_ENV, PROFILE_NAME, SEMANTIC_DEFAULTS, SYNC_OWNERS,
                             SYNC_OWNER_DEFAULT, ProfileError,
                             auto_recall_settings, default_config_path, env_prefix, load_config, load_state_layout,
                             obsidian_git_diagnostics, pi_tool_settings, profile_config_path, profile_name, profile_report,
                             saved_python, select_profile_option, selection_env, semantic_settings, state_agreement,
                             symlinked_config_component, sync_settings)
from module_loading import load_source
from python_probe import MIN_PYTHON, MIN_PYTHON_TEXT, explicit_python, gap, saved_problem
import drive_hygiene
import semantic_profiles
import search_lifecycle
import retrieval_filters
import retrieval_policy

INDEX_MODULE = load_source("wiki_cli_bm25", str(Path(__file__).with_name("bm25-index.py")))
RETRIEVAL_MODULE = load_source("wiki_cli_retrieve", str(Path(__file__).with_name("retrieval.py")))
LIFECYCLE_MODULE = load_source("wiki_cli_lifecycle", str(Path(__file__).with_name("wiki_lifecycle.py")))
DEFAULT_INDEX = Path(".vault-meta/retrieval/bm25.json")
MAX_EXCERPT = 360
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
DOCTOR_SCHEMA_VERSION = 2
SEMANTIC_CACHE = Path(".vault-meta/retrieval/chunks.json")
SETUP_DOC = "docs/setup.md"
AGENTS_DOC = "docs/agents.md"
READS_MODULE = load_source("wiki_cli_retrieval_reads", str(Path(__file__).with_name("retrieval_reads.py")))


def config_path(explicit: str | None) -> Path:
    return default_config_path(explicit)


def resolve_vault(explicit: str | None, config: dict[str, Any] | None) -> Path | None:
    # An explicit argument names a filesystem path, not a whitespace-padded setting.
    # Keep environment and config selection semantics unchanged.
    selected = explicit
    if not selected:
        selected = os.environ.get("OBSIDIAN_VAULT_PATH")
        if isinstance(selected, str):
            selected = selected.strip() or None
    if selected is None and config and isinstance(config.get("vaultPath"), str):
        selected = config["vaultPath"]
    if not selected:
        return None
    path = Path(selected).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    # Resolve explicit paths in filesystem order: a symlink can change where
    # a following '..' leads. Keep existing env/config normalization intact.
    return path.resolve() if explicit else Path(os.path.abspath(path)).resolve()


def state_location(vault: Path, rel: Path | str, *subdirs: str) -> tuple[Path, str | None]:
    """Where this vault keeps ``rel`` (a ``.vault-meta/...`` default) and why that location cannot be trusted, if so.

    The reason is set when a state directory is a symlink or the external state layout is unusable
    (symlinked component, marker for another vault); callers report it like a symlinked cache path.
    """
    try:
        path = INDEX_MODULE.state_file(vault, rel)
        chain = INDEX_MODULE.state_chain(vault, *subdirs)
    except OSError as exc:
        return vault / rel, f"retrieval state unavailable: {exc}"
    return path, ("retrieval cache path contains a symlink" if any(os.path.islink(item) for item in chain) else None)


def configured_sync_owner(config: dict[str, Any] | None) -> str:
    """The configured ``sync.owner``; an invalid value (the config is then invalid too) reports the default."""
    settings = sync_settings(config)
    return settings["owner"] if settings["valid"] else SYNC_OWNER_DEFAULT


def exclusion_status(vault: Path, sync_owner: str = SYNC_OWNER_DEFAULT) -> dict[str, Any]:
    if sync_owner in EXTERNAL_SYNC_OWNERS:
        return {"applicable": False, "effective": None, "tracked": None, "reason": "state-outside-vault",
                "detail": f"sync.owner is \"{sync_owner}\": derived state belongs outside the vault, so no Git-ignore check applies"}
    try:
        external = INDEX_MODULE.external_layout(vault)
    except OSError as exc:
        return {"applicable": True, "effective": False, "tracked": None, "detail": str(exc)}
    if external is not None:
        return {"applicable": False, "effective": None, "tracked": None, "reason": "state-outside-vault",
                "detail": "derived state lives outside the vault (external state layout); nothing is Git-ignored"}
    try:
        repo = LIFECYCLE_MODULE.git_worktree(vault)
        if repo is None:
            return {"applicable": False, "effective": None, "tracked": None, "detail": "vault is not a Git worktree"}
        visible = []
        tracked_paths = []
        for label in LIFECYCLE_MODULE.GIT_SCOPES:
            visible.extend(LIFECYCLE_MODULE.visible_outputs(vault, label))
            tracked_paths.extend(LIFECYCLE_MODULE.tracked_outputs(vault, label))
        detail = ("not effectively ignored: " + ", ".join(visible) if visible
                  else "all derived-state scopes and outputs ignored")
        return {"applicable": True, "effective": not visible, "tracked": bool(tracked_paths),
                "trackedPaths": tracked_paths[:20], "parentWorktree": repo != vault.resolve(), "detail": detail}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"applicable": True, "effective": False, "tracked": None, "detail": str(exc)}


def doctor(config_file: Path, config: dict[str, Any] | None, config_error: str | None, vault: Path | None,
           okf_upgrade: bool = True, client: str = "cli", quick: bool = False) -> dict[str, Any]:
    """The full report by default. ``quick`` (`doctor --quick`) opens only pages whose file fingerprint changed since
    the index build and leaves out the checks that read every page; `depth` names what was left out."""
    okf_upgrade = okf_upgrade and not quick
    checks: dict[str, Any] = {
        "depth": {"level": "quick" if quick else "full", "freshness": "file-fingerprint" if quick else "content-hash",
                  "skipped": [name for name, left_out in (("okfUpgrade", not okf_upgrade), ("retrievalPolicy", quick),
                                                          ("semanticCoverage", quick)) if left_out]},
        "config": {"path": str(config_file), "valid": config_error is None, "exists": os.path.exists(config_file), "error": config_error},
        "dependencies": {"python": sys.version.split()[0], "pythonMinimum": MIN_PYTHON_TEXT,
                         "pythonSupported": sys.version_info >= MIN_PYTHON,
                         "pythonError": None if sys.version_info >= MIN_PYTHON else f"Python {MIN_PYTHON_TEXT} or newer is required; select a supported Python environment for both clients.",
                         "pyyaml": importlib.util.find_spec("yaml") is not None,
                         "git": bool(shutil.which("git"))},
        "vault": str(vault) if vault else None,
        "retrievalPolicy": retrieval_policy_report(None),
    }
    if (saved := saved_python(config)):
        checks["dependencies"]["savedPython"] = {"path": saved, "problem": (problem := saved_problem(saved) or None)}
        if problem and explicit_python() and not gap():
            checks["dependencies"]["savedPython"].update({"overridden": True, "note": (
                f"saved Python {saved} {problem}. PYTHON overrides it here, so this run is not affected; "
                "clients without PYTHON are refused wiki writes. Run `doctor` without PYTHON for the repair")})
    if vault is None:
        checks.update({"cacheExclusions": {"applicable": False, "effective": None, "detail": "no vault selected"},
                       "lifecycle": {"pending": False, "count": 0, "state": "unavailable: no vault selected"},
                       "retrieval": {"ready": False, "indexExists": False, "reason": "no vault selected"}})
        return public_doctor(add_okf_upgrade(add_readiness(checks, config_file, config, config_error, vault), vault, okf_upgrade), client, config, config_error, vault)
    wiki = vault / "wiki"
    checks["vaultExists"] = os.path.isdir(vault) and not os.path.islink(vault)
    checks["wikiExists"] = os.path.isdir(wiki) and not os.path.islink(wiki)
    checks["cacheExclusions"] = exclusion_status(vault, configured_sync_owner(config))
    # The online-only scan only lstat()s pages, so it runs before the deep freshness check below, which opens (and on a
    # streaming drive may download) every page.
    online_only = (drive_hygiene.online_only_pages(vault)
                   if checks["vaultExists"] and configured_sync_owner(config) == "external" else None)
    lifecycle: dict[str, Any] = {"pending": False, "count": 0, "state": "clean"}
    try:
        state_path = INDEX_MODULE.state_file(vault, ".vault-meta/lifecycle/state.json")
        if any(os.path.islink(item) for item in INDEX_MODULE.state_chain(vault, "lifecycle")):
            raise ValueError("lifecycle state parent is symlinked")
        if os.path.islink(state_path):
            raise ValueError("lifecycle state is a symlink")
        try:
            os.lstat(state_path)  # unlike os.path.exists, fails when the directory cannot be read
            present = True
        except FileNotFoundError:
            present = False
        if present:
            if not os.path.isfile(state_path):
                raise ValueError("lifecycle state is not a regular file")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("lifecycle state root must be a JSON object")
            if state.get("version") != 1 or state.get("vault") != str(vault) or not isinstance(state.get("pending"), dict):
                raise ValueError("lifecycle state has an incompatible vault boundary")
            pending = state["pending"]
            lifecycle.update({"pending": bool(pending), "count": len(pending), "state": "pending" if pending else "clean",
                              "paths": [path for path in sorted(pending) if _may_name(vault, path)][:20]})
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        lifecycle.update({"state": "unavailable", "error": str(exc)})
    checks["lifecycle"] = lifecycle
    # Interrupted reviewed batches stay recoverable (`batch-recover`, or MCP wiki_batch_recover by plan hash).
    checks["batches"] = {"unfinished": [], "unfinishedCount": 0, "unreadable": 0}
    if checks["vaultExists"]:
        try:
            if any(os.path.islink(item) for item in INDEX_MODULE.state_chain(vault, "lifecycle", "batches")):
                raise ValueError("batch journal parent is symlinked")
            checks["batches"] = load_source("wiki_cli_batch", str(Path(__file__).with_name("wiki_batch.py"))).batch_status(vault)
        except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
            checks["batches"]["error"] = str(exc)
    index, unsafe_state = state_location(vault, DEFAULT_INDEX, "retrieval")
    index_valid = False
    reason = "index missing"
    if unsafe_state:
        reason = unsafe_state
    elif os.path.islink(index):
        reason = "index is a symlink"
    elif os.path.isfile(index):
        try:
            data = INDEX_MODULE.load_index(index)
            index_valid, reason = True, None
        except (OSError, ValueError, KeyError, TypeError, OverflowError, json.JSONDecodeError) as exc:
            reason = f"index invalid: {exc}"
    retrieval = {"ready": index_valid, "indexExists": os.path.isfile(index) and not os.path.islink(index),
                 "index": str(index), "reason": reason}
    if index_valid:
        retrieval["freshness"] = freshness(data, vault, deep=not quick)
        if not INDEX_MODULE.history_available(index, data):
            retrieval.update({"ready": False, "reason": "historical index missing or invalid; rebuild with build"})
        elif retrieval["freshness"] in {"stale", "stale-projection", "pending-content", "pending-refresh", "unknown"}:
            retrieval.update({"ready": False, "reason": "index is stale; use the reviewed index-build workflow"})
    if checks["vaultExists"] and checks["wikiExists"] and not quick:
        checks["retrievalPolicy"] = retrieval_policy_report(vault)
    retry = LIFECYCLE_MODULE.retrieval_status(vault)
    retrieval["retry"] = retry
    features = config.get("features") if isinstance(config, dict) else None
    retrieval["automaticRefreshEnabled"] = features.get("retrievalRefresh") is not False if isinstance(features, dict) else True if features is None else None
    if retry.get("pending") or retry.get("error"):
        retrieval.update({"ready": False, "reason": "published wiki batch has a pending retrieval refresh" if retry.get("pending") else retry["error"]})
    checks["retrieval"] = retrieval
    return public_doctor(add_okf_upgrade(add_readiness(checks, config_file, config, config_error, vault, online_only), vault, okf_upgrade),
                         client, config, config_error, vault)


def _may_name(vault: Path, page: str) -> bool:
    """Whether a diagnostic may name this pending page; a page that no longer exists declares nothing."""
    try:
        return retrieval_policy.discoverable(INDEX_MODULE.bm25_sources.read_source(vault, page, INDEX_MODULE.RESERVED)[0].decode("utf-8", errors="replace"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False


def retrieval_policy_report(vault: Path | None) -> dict[str, Any]:
    """Doctor's `retrievalPolicy` section: counts of `x-osb-retrieval` declarations, never page names.

    ``excludedInSemanticCache`` is how many excluded or removed pages the semantic cache still lists (null when unknown)."""
    report: dict[str, Any] = {"complete": False, "pages": {name: 0 for name in retrieval_policy.POLICIES}, "notUnderstood": 0, "excludedInSemanticCache": None}
    if vault is None:
        return report
    known = {}
    try:
        for page in INDEX_MODULE.bm25_sources.scan(vault, INDEX_MODULE.RESERVED):
            source = INDEX_MODULE.bm25_sources.read_source(vault, page, INDEX_MODULE.RESERVED)[0].decode("utf-8", errors="replace")
            declared = retrieval_policy.policy(source)
            known[page] = declared in (None, "no-recall")
            if declared:
                report["pages"][declared] += 1
                report["notUnderstood"] += retrieval_policy.misdeclared(source)
        report["complete"] = True
        chunks = load_source("wiki_cli_semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
        report["excludedInSemanticCache"] = chunks.excluded_in_cache(vault, known)
    except (OSError, ValueError):
        pass
    return report


def retrieval_policy_line(report: dict[str, Any]) -> str | None:
    """One human summary line, quiet when no page declares a policy."""
    if not any(report["pages"].values()):
        return None
    parts = [f"{count} {name}" for name, count in report["pages"].items() if count]
    if report["notUnderstood"]:
        parts.append(f"{report['notUnderstood']} of them with a value that was not understood")
    if report["excludedInSemanticCache"]:
        parts.append(f"{report['excludedInSemanticCache']} excluded or removed pages still in the semantic cache; run build --semantic-chunks")
    return "Retrieval policy: " + ", ".join(parts)


def public_doctor(checks: dict[str, Any], client: str, config: dict[str, Any] | None,
                  config_error: str | None, vault: Path | None) -> dict[str, Any]:
    checks["readiness"]["diagnostics"] = {key: checks.pop(key) for key in ("cacheExclusions", "lifecycle", "retrieval")}
    if client in {"mcp-read", "mcp-all"}:
        for capability in checks["capabilities"].values():
            capability.pop("commands", None)
        for name in ("evidenceReport", "sourceChecks"):
            capability = checks["capabilities"][name]
            capability.update(state="unavailable", reason="cli-only", detail=None)
        if client == "mcp-read":
            checks["capabilities"]["reviewedWrites"].update(state="unavailable", reason="cli-only", detail=None)
        elif config_error is None:
            # MCP batch tools have no vault input: resolve their target exactly as
            # the write command does, independently of the doctor's read override.
            try:
                write_vault = resolve_vault(None, config)
                valid_target = (write_vault is not None and os.path.isdir(write_vault)
                                and not os.path.islink(write_vault) and os.path.isdir(write_vault / "wiki")
                                and not os.path.islink(write_vault / "wiki"))
            except (OSError, ValueError, RuntimeError):
                write_vault, valid_target = None, False
            if not valid_target:
                checks["capabilities"]["reviewedWrites"].update(state="unavailable", reason="write-vault-unavailable", detail=None)
            elif write_vault != vault:
                checks["capabilities"]["reviewedWrites"].update(state="unavailable", reason="write-vault-mismatch", detail=None)
        semantic = checks["capabilities"]["semanticRerank"]
        if semantic["detail"]:
            semantic["detail"] = (semantic["detail"].replace("rebuild with `build --semantic-chunks` to report it", "rebuild the semantic cache to report it")
                                  .replace("; rebuild with build --semantic-chunks", "; rebuild the semantic cache")
                                  .replace("--hybrid", "hybrid search"))
        for section in ("readiness", "autoRecall", "okfUpgrade", "connect"):
            checks[section].pop("nextActions", None)
    checks.pop("vaultExists", None)
    checks.pop("wikiExists", None)
    if (profiles := profile_report(checks["config"]["path"])) is not None:  # additive: absent without profiles
        checks["profiles"] = profiles
    return checks


SERVICE_NOT_PROBED = "the loopback embedding service is not probed"


def add_semantic_probe(output: dict[str, Any], url: str, model: str, timeout: float) -> None:
    """Opt-in (`doctor --probe-semantic`): one bounded loopback embedding request. Default doctor never calls it."""
    chunks = load_source("wiki_cli_semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
    probe = chunks.probe_model(url, model, timeout)
    capability = output["capabilities"]["semanticRerank"]
    capability["probe"] = probe
    if probe["loads"] and capability["reason"] == "service-not-probed":
        capability.update({"reason": None, "detail": capability["detail"].replace(SERVICE_NOT_PROBED, "the loopback embedding service answered this probe")})
    # A refused endpoint says nothing about the model; only an embed or load failure relabels the state.
    if not probe["loads"] and probe["code"] != "invalid-endpoint" and capability["state"] in {"supported", "stale"}:
        capability.update({"state": "unavailable", "reason": "model-load-failed",
                           "detail": f"{model} did not embed ({probe['code']}" + (f": {probe['error']}" if probe["error"] else "") + ")"})


def add_filesystem_probe(output: dict[str, Any], directory: str) -> None:
    """Opt-in (`doctor --probe-filesystem DIR`): creates and removes one temporary subdirectory of DIR. Default doctor never calls it."""
    fs_probe = load_source("wiki_cli_fs_probe", str(Path(__file__).with_name("fs_probe.py")))
    try:
        output["filesystemProbe"] = fs_probe.probe(Path(directory))
    except fs_probe.ProbeError as exc:
        output["filesystemProbe"] = {"schemaVersion": fs_probe.SCHEMA_VERSION, "directory": directory, "error": str(exc), "allOk": False}


def semantic_report(config: dict[str, Any] | None, vault: Path | None) -> dict[str, Any]:
    """Doctor's `semantic` section: the normalized `features.semantic` settings, their validity and what the
    cache was built for. Reads only the config and a bounded cache prefix: no request, no full cache parse."""
    settings = semantic_settings(config)
    options = semantic_profiles.resolve(settings)
    report: dict[str, Any] = {**settings, "resolvedProfile": options["profile"]["name"],
                              "refreshActive": bool(settings["enabled"] and settings["refresh"]), "cache": None}
    if vault is None:
        return report
    try:
        path, unsafe_state = state_location(vault, SEMANTIC_CACHE, "retrieval")
        if not unsafe_state and not os.path.islink(path) and os.path.isfile(path):
            chunks = load_source("wiki_cli_semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
            held = chunks.read_identity(path)
            next_cache = state_location(vault, chunks.NEXT_CACHE)[0]
            report["cache"] = {"model": held["model"] if held else None,
                               "matchesConfig": (held["model"], held["scheme"]) == (options["model"], chunks.input_scheme(options["prompt"])) if held else None,
                               "migrationPending": os.path.isfile(next_cache) and not os.path.islink(next_cache)}
    except OSError:
        pass
    return report


OKF_UPGRADE_TARGET = "0.3"


def okf_lint() -> Any:
    """lint.py, which owns the readiness counts and their wording; loaded only when a scan or its summary needs it."""
    return sys.modules.get("wiki_cli_okf_lint") or load_source("wiki_cli_okf_lint", str(PACKAGE_ROOT / "skills/wiki/scripts/okf_mw/lint.py"))


def add_okf_upgrade(checks: dict[str, Any], vault: Path | None, scan: bool = True) -> dict[str, Any]:
    """Additive `okfUpgrade` section: what blocks declaring OKF 0.3 in the wiki bundle.

    Read-only and in-process: it reuses lint.py's path-field, status and timestamp logic
    (which in turn uses validate.py) under a scan deadline, never a subprocess per page.
    `ready` is true only for a complete scan with no blocking count; `informational` counts never block.
    The section is always present; `scan=False` (`doctor --skip-okf-upgrade`, for latency-sensitive
    callers) leaves `skipped: true` and no counts instead of walking the wiki.
    """
    state: dict[str, Any] = {"declared": None, "target": OKF_UPGRADE_TARGET, "skipped": not scan, "ready": False, "complete": False,
                             "reason": None if scan else "skipped", "pagesScanned": 0, "counts": None, "informational": None, "nextActions": []}
    if scan and (vault is None or not checks.get("wikiExists")):
        state["reason"] = "wiki-unavailable"
    elif scan:
        try:
            state.update(okf_lint().okf_upgrade_readiness(vault))
        except (ImportError, OSError, ValueError) as exc:
            state["reason"] = f"scan-failed: {exc}"
    if state["counts"] is not None and not (state["ready"] and state["declared"] == OKF_UPGRADE_TARGET):
        # Both suggestions are read-only: without `--plan` the command is the report (#86 A1, choice 4), and `--plan`
        # writes nothing. Applying a plan needs its reviewed planHash and is never suggested.
        argv = [sys.executable, str(PACKAGE_ROOT / "scripts/obsidian-second-brain.py"), "okf-upgrade", "--vault", str(vault), "--to", OKF_UPGRADE_TARGET]
        env = selection_env(checks["config"]["path"])
        command = shlex.join(argv[2:])
        state["nextActions"] = [_action(
            "okf-upgrade-plan", f"Preview the plan that bumps okf_version to {OKF_UPGRADE_TARGET}: `{command} --plan --steps version`; no blocking findings remain.",
            "okf-v03-upgrade-readiness", [*argv, "--plan", "--steps", "version"], env=env) if state["ready"] else _action(
            "okf-upgrade-report", f"List every page behind the blocking counts: `{command}` (read-only; add --json for per-page findings).",
            "okf-v03-upgrade-readiness", argv, env=env)]
    checks["okfUpgrade"] = state
    return checks


def okf_upgrade_line(state: dict[str, Any]) -> str | None:
    """One human summary line, quiet when the vault is ready (and nothing would turn into a dead link) or cannot be scanned."""
    if state["counts"] is None:
        return None
    # Under a declared 0.3 an unresolved path is already a lint `dead_links` entry, so only a bump makes it new.
    unresolved = 0 if state["declared"] == state["target"] else state["informational"]["unresolvedPaths"]
    if state["ready"] and not unresolved:
        return None
    blocking = ", ".join(f"{state['counts'][key]} {label}" for key, label in okf_lint().UPGRADE_BLOCKING_LABELS.items() if state["counts"][key])
    parts = []
    if not state["complete"]:  # the scan stopped early: counts are lower bounds and there is no verdict
        parts.append(f"partial scan, complete: false, {state['pagesScanned']} pages scanned" + (f"; counts so far: {blocking}" if blocking else ""))
    elif blocking:
        parts.append(blocking)
    if unresolved:
        parts.append(f"{unresolved} unresolved path field(s) would become dead links")
    verdict = f"ready for {state['target']}" if state["ready"] else "has blocking findings" if state["declared"] == state["target"] else f"not ready for {state['target']}"
    return f"OKF upgrade: declared {state['declared'] or 'none'}, {verdict} ({'; '.join(parts) or state['reason']})"


# Readiness/capability discovery (schema v1). Additive to the legacy doctor keys:
# it reuses the facts gathered above plus cheap static lstat/read checks, never
# probes Ollama or the Obsidian app, writes, or runs suggestions. Besides the OKF upgrade scan, the
# semantic coverage hashes the eligible pages a semantic cache lists.
CAPABILITY_COMMANDS = {
    "lexicalSearch": ["search", "build"],
    "spanReads": ["read --start/--end"],
    "sectionReads": ["outline", "read --section"],
    "evidenceReport": ["evidence-report"],
    "reviewedWrites": ["batch-*", "capture-*", "observe-*", "baseline-*"],
    "sourceChecks": ["source-check", "source-history"],
    "semanticRerank": ["search --hybrid", "build --semantic-chunks"],
}
COVERAGE_UNKNOWN_DETAIL = ("coverage unknown: the cache predates the coverage header; "
                           "rebuild with `build --semantic-chunks` to report it")
COVERAGE_SKIPPED_DETAIL = "coverage not measured by --quick"
OBSIDIAN_GIT_CODES = ("obsidian-git-missing", "obsidian-git-invalid", "obsidian-git-incompatible", "obsidian-git-disabled")


def package_version() -> str | None:
    try:
        version = json.loads((PACKAGE_ROOT / "package.json").read_text(encoding="utf-8")).get("version")
    except (OSError, UnicodeError, ValueError, AttributeError):
        return None
    return version if isinstance(version, str) else None


def _configured_vault(config: dict[str, Any] | None) -> Path | None:
    """Resolve only the config's own selection, mirroring resolve_vault without overrides."""
    value = config.get("vaultPath") if isinstance(config, dict) else None
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return Path(os.path.abspath(path)).resolve()


def _symlinked(*paths: Path) -> bool:
    return any(os.path.islink(path) for path in paths)


def _action(code: str, summary: str, anchor: str, argv: list[str] | None = None, *, doc: str = SETUP_DOC,
            env: dict[str, str] | None = None, mutates: bool = False, review: bool = False,
            manual: bool = False, choices: list[str] | None = None) -> dict[str, Any]:
    """A suggestion only: doctor never executes it. argv is anchored at this package root.

    ``choices`` lists the values the user must pick for the option that argv ends with (no existing manual
    action carries a placeholder, so the value is simply left out of argv).
    """
    action: dict[str, Any] = {"code": code, "summary": summary, "doc": f"{doc}#{anchor}" if anchor else doc,
                              "argv": argv, "mutates": mutates, "requiresReview": review, "manual": manual}
    if choices:
        action["choices"] = choices
    if env:
        action["env"] = env
    return action


def _git_worktree_root(vault: Path) -> bool:
    """Read-only: the vault is itself a Git worktree root (``git rev-parse --show-toplevel`` names it)."""
    try:
        return LIFECYCLE_MODULE.git_worktree(vault) == vault.resolve()
    except (OSError, subprocess.SubprocessError):
        return False


def _configure_new_config(python: str, cli: str, vault: Path | None, env: dict[str, str], sync_owner: str) -> dict[str, Any]:
    """The preview for a missing config: a new config needs an explicit ``--sync-owner`` (``sync-owner-required``).

    A Git worktree root with a ready Obsidian Git plugin is the Obsidian Git workflow, so that owner is filled in.
    Anything else is the user's choice (``external`` and ``none`` keep state outside the vault), so the action is
    manual and its argv stops at ``--sync-owner`` with the options in ``choices``. A setup preview that already
    names ``external`` or ``none`` keeps that choice.
    """
    code, anchor = "preview-configure", "4-preview-the-configuration-profile"
    argv = [python, cli, "setup", "--vault", str(vault), "--configure", "--sync-owner"]
    chosen = sync_owner if sync_owner in EXTERNAL_SYNC_OWNERS else None
    if not chosen and vault is not None and _git_worktree_root(vault) and not obsidian_git_diagnostics(vault):
        chosen = "obsidian-git"
    if chosen:
        return _action(code, "Preview the reviewed configuration plan for the selected vault; apply only its reviewed plan hash.",
                       anchor, [*argv, chosen], env=env)
    return _action(code, "A new config needs an explicit sync owner: choose obsidian-git, external or none, add it after --sync-owner, "
                         "then preview; apply only its reviewed plan hash.", anchor, argv, env=env, manual=True,
                   choices=list(SYNC_OWNERS))


STATE_LAYOUT_CODES = ("state-layout-missing", "state-layout-unexpected", "state-layout-mismatch", "state-layout-unsafe",
                      "state-layout-invalid", "state-layout-unavailable")


def _recover_batch_action(vault: Path, config_file: Path, batch_id: str) -> dict[str, Any]:
    """The recovery to run before any change to the config: a batch journal is bound to the config bytes."""
    placeholder = bool(gap())
    python = "<python-with-PyYAML>" if placeholder else sys.executable
    return _action(
        "recover-batch", "Recover the unfinished reviewed batch before changing the config, which it is bound to"
        + (f"; replace the placeholder with a Python {MIN_PYTHON_TEXT}+ that has PyYAML" if placeholder else "") + ".",
        "which-python-runs", [python, str(PACKAGE_ROOT / "scripts/obsidian-second-brain.py"), "batch-recover", "--vault", str(vault),
                              "--batch-id", batch_id],
        env={"PYTHON": python, **selection_env(config_file)}, mutates=True, review=True, manual=placeholder)


def _next_actions(reason: str, vault: Path | None, config_file: Path, sync_owner: str = SYNC_OWNER_DEFAULT) -> list[dict[str, Any]]:
    python = sys.executable
    cli = str(PACKAGE_ROOT / "scripts/obsidian-second-brain.py")
    env = selection_env(config_file)
    scaffold = _action("preview-scaffold", "Preview the reviewed wiki scaffold for the selected vault; apply only its reviewed plan hash.",
                       "2-scaffold-a-new-wiki", [python, cli, "setup", "--vault", str(vault)], env=env)
    configure = _action("preview-configure", "Preview the reviewed configuration plan for the selected vault; apply only its reviewed plan hash.",
                        "4-preview-the-configuration-profile", [python, cli, "setup", "--vault", str(vault), "--configure"], env=env)
    build = _action("build-index", "Rebuild the derived BM25 cache after reviewing pending changes (explicit, derived-state write).",
                    "local-retrieval", [python, str(PACKAGE_ROOT / "scripts/obsidian-second-brain.py"), "build", "--vault", str(vault)],
                    env=env if PROFILE_ENV in env else None, mutates=True, review=True)
    new_config = _configure_new_config(python, cli, vault, env, sync_owner) if reason == "config-missing" else None  # runs git, so only when needed
    repair = [python, cli, "setup", "--vault", str(vault), "--configure", "--python"] if vault else None
    if repair and not gap():
        repair.append(python)
    actions = {
        "saved-python-unusable": [_action(
            "repair-saved-python", f"Preview the reviewed setup that saves a Python {MIN_PYTHON_TEXT}+ with PyYAML; apply only its reviewed plan hash.",
            "1-prepare-tools-and-select-paths", repair, env=env, manual=not repair or repair[-1] != python)],
        "python-unsupported": [_action("select-python", f"Select a Python {MIN_PYTHON_TEXT}+ environment for both clients.", "1-prepare-tools-and-select-paths", manual=True)],
        "pyyaml-missing": [_action("install-requirements", "Install the shipped requirements into this Python environment.",
                                   "1-prepare-tools-and-select-paths",
                                   [python, "-m", "pip", "install", "-r", str(PACKAGE_ROOT / "requirements.txt")],
                                   mutates=True, review=True, manual=True)],
        "config-missing-no-vault": [_action("choose-vault", "Choose an absolute vault path, then preview the reviewed scaffold for it.", "2-scaffold-a-new-wiki", manual=True)],
        "vault-null": [_action("choose-vault", "Choose an absolute vault path explicitly, then preview the reviewed configuration for it.", "selected-config-and-repair", manual=True)],
        "profile-missing": [_action("choose-profile", "Create the selected profile with `setup --profile <name> --vault <vault> --configure --sync-owner <owner>` "
                                    "(preview, then apply its plan hash), or select another profile.", "selected-config-and-repair", manual=True, review=True)],
        "profile-invalid": [_action("repair-profile", "Repair the selected profile file as the error says, preserving unrelated fields, or select another profile.",
                                    "selected-config-and-repair", manual=True, review=True)],
        "profile-conflict": [_action("fix-selection", "Unset the selection the error names, or make the two agree.", "selected-config-and-repair", manual=True)],
        "config-invalid": [_action("repair-config", "Run the setup preview if the config error names one; otherwise review a minimal repair of the selected config. Preserve unrelated fields.", "selected-config-and-repair", manual=True, review=True)],
        "vault-missing": [scaffold],
        "vault-not-directory": [_action("choose-vault", "The selected vault is not a directory; choose the intended vault path.", "selected-config-and-repair", manual=True)],
        "wiki-missing": [scaffold],
        "wiki-index-missing": [scaffold],
        "wiki-unsafe": [_action("inspect-wiki-path", "Inspect the wiki path; setup refuses a symlinked or non-directory wiki.", "2-scaffold-a-new-wiki", manual=True)],
        "config-missing": [new_config],
        "config-vault-null": [configure],
        "cache-exclusions-ineffective": [configure],
        "config-path-unsafe": [_action("inspect-config-path", "Setup refuses a symlinked agent config path; select a non-symlinked OBSIDIAN_AGENT_CONFIG path.", "selected-config-and-repair", manual=True)],
        "config-selects-other-vault": [_action("review-config-selection", "The config selects another vault; it is preserved, never retargeted automatically.", "selected-config-and-repair", manual=True)],
        "obsidian-settings-unsafe": [_action("inspect-obsidian-settings", "Inspect Obsidian settings; setup refuses symlinked or non-directory settings.", "3-install-and-enable-obsidian-git", manual=True)],
        "git-missing": [_action("install-git", "Install Git; Obsidian Git needs it.", "1-prepare-tools-and-select-paths", manual=True)],
        "vault-not-git-worktree": [_action("set-up-vault-git", "Use the owner-controlled Obsidian Git workflow to initialize or select the vault repository.", "3-install-and-enable-obsidian-git", manual=True)],
        "derived-state-tracked": [_action("review-derived-state", "Derived retrieval/lifecycle state is tracked in Git; review the ignore and privacy guidance.", "",
                                          doc="skills/wiki/references/git-setup.md", manual=True)],
        "lifecycle-pending": [_action("finish-wiki-session", "Captured wiki writes finalize at the end of the writing session; repair invalid pages if any.", "5-use-the-wiki-from-the-source-workspace", manual=True)],
        "lifecycle-state-unreadable": [_action("inspect-lifecycle-state", "Inspect the lifecycle state reported by doctor; do not delete it to force progress.", "check-a-problem", manual=True)],
        "index-missing": [build], "index-stale": [build], "index-invalid": [build], "retrieval-refresh-pending": [build],
        "index-unsafe": [_action("inspect-retrieval-cache", "Inspect the symlinked retrieval cache path; build refuses it.", "local-retrieval", manual=True)],
        "retrieval-state-unknown": [_action("inspect-retrieval-state", "Inspect the retrieval state reported by doctor.", "check-a-problem", manual=True)],
    }
    inspect_state = _action("inspect-state-layout", "Inspect the state directory and marker doctor reports; nothing there is changed or deleted automatically.",
                            "check-a-problem", manual=True)
    actions["state-layout-missing"] = [_action(
        "configure-external-state", f"Preview the reviewed setup that creates the external state layout for sync.owner \"{sync_owner}\"; apply only its reviewed plan hash.",
        "4-preview-the-configuration-profile",
        [python, cli, "setup", "--vault", str(vault), "--configure", "--sync-owner", sync_owner], env=env, manual=True)]
    switch_back = [python, cli, "setup", "--vault", str(vault), "--configure", "--sync-owner", "obsidian-git"]
    block = (load_config(config_file, for_guard=True)[0] or {}).get("sync") if reason == "state-layout-unexpected" else None
    if isinstance(block, dict) and block.get("owner") == "obsidian-git":
        actions["state-layout-unexpected"] = [_action(
            "complete-owner-switch", "sync.owner is obsidian-git but this vault still has an external state layout. Preview the switch back, which also "
            "completes an interrupted one; apply only its reviewed plan hash. To stay external instead, preview with --sync-owner set to the owner the marker records.",
            "switching-back-to-obsidian-git", switch_back, env=env, manual=True)]
    else:
        actions["state-layout-unexpected"] = [_action(
            "review-sync-owner", "sync.owner is obsidian-git (the default) but this vault has an external state layout; set sync.owner to the owner its "
            "marker records, or switch back with setup --configure --sync-owner obsidian-git.",
            "selected-config-and-repair", manual=True, review=True)]
    for code in STATE_LAYOUT_CODES[2:]:
        actions[code] = [inspect_state]
    for code in OBSIDIAN_GIT_CODES:
        actions[code] = [_action("install-obsidian-git", "Install or enable Obsidian Git 2.39.0+ in Obsidian (Settings > Community plugins).",
                                 "3-install-and-enable-obsidian-git", manual=True)]
    actions["freshness-unknown"] = actions["retrieval-state-unknown"]
    actions["wiki-not-directory"] = actions["wiki-unsafe"]
    actions["content-pending"] = actions["lifecycle-pending"]
    return actions.get(reason, [])



def _retrieval_code(retrieval: dict[str, Any], vault: Path) -> tuple[str, str | None]:
    """Map the legacy retrieval check to (state, reason code)."""
    if retrieval.get("ready"):
        return "ready", None
    reason = retrieval.get("reason") or ""
    index, unsafe_state = state_location(vault, DEFAULT_INDEX, "retrieval")
    if unsafe_state or os.path.islink(index) or "symlink" in reason or reason.startswith("retrieval state unavailable"):
        return "unavailable", "index-unsafe"
    if not retrieval.get("indexExists"):
        return "unavailable", "index-missing"
    if reason.startswith("index invalid"):
        return "unavailable", "index-invalid"
    retry = retrieval.get("retry") or {}
    if retry.get("error"):
        return "unknown", "retrieval-state-unknown"
    if retry.get("pending"):
        return "unavailable", "retrieval-refresh-pending"
    return {"pending-content": ("unavailable", "content-pending"), "pending-refresh": ("unavailable", "retrieval-refresh-pending"),
            "stale": ("unavailable", "index-stale"), "stale-projection": ("unavailable", "index-stale")}.get(
                retrieval.get("freshness"), ("unknown", "freshness-unknown"))


def _stage(name: str, status: str, reason: str | None = None, detail: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"name": name, "status": status, "reason": reason, "detail": detail, **extra}


def _capability(state: str, reason: str | None, detail: str | None, name: str, **extra: Any) -> dict[str, Any]:
    return {"state": state, "reason": reason, "detail": detail, "commands": CAPABILITY_COMMANDS[name], **extra}


def add_readiness(checks: dict[str, Any], config_file: Path, config: dict[str, Any] | None,
                  config_error: str | None, vault: Path | None, online_only: dict[str, Any] | None = None) -> dict[str, Any]:
    deps = checks["dependencies"]
    markdown_it = importlib.util.find_spec("markdown_it") is not None
    config_exists = checks["config"]["exists"]
    vault_ok = vault is not None and bool(checks.get("vaultExists"))
    wiki_ok = vault_ok and bool(checks.get("wikiExists"))

    saved = deps.get("savedPython") or {}
    if saved.get("overridden"):
        saved = {}
    package_problems = [code for code, failed in (("saved-python-unusable", saved.get("problem")),
                                                  ("python-unsupported", not deps["pythonSupported"]),
                                                  ("pyyaml-missing", not deps["pyyaml"])) if failed]
    stages = [_stage("package", "blocked" if package_problems else "ok", package_problems[0] if package_problems else None,
                     (f"saved Python {saved['path']} {saved['problem']}; wiki writes are refused" if saved.get("problem")
                      else f"Python {MIN_PYTHON_TEXT}+ and PyYAML are required") if package_problems else None,
                     root=str(PACKAGE_ROOT), version=package_version(), python=deps["python"], problems=package_problems,
                     optional={"markdownItPy": markdown_it, "git": deps["git"]})]

    configured = _configured_vault(config) if config_error is None else None
    # A refused profile keeps its own code wherever a broken config is reported.
    invalid = None if config_error is None else config_error.partition(":")[0] if config_error.startswith("profile-") else "config-invalid"
    if vault is None:
        reason = invalid or ("config-missing-no-vault" if not config_exists else "vault-null")
        stages.append(_stage("vaultSelected", "blocked", reason, "no vault is selected", source=None))
    else:
        # Attribution only: an otherwise-invalid config can still select its vaultPath.
        source = "config" if _configured_vault(config) == vault else "override"
        if not os.path.exists(vault):
            stages.append(_stage("vaultSelected", "blocked", "vault-missing", "the selected vault path does not exist", source=source))
        elif not vault_ok:
            stages.append(_stage("vaultSelected", "blocked", "vault-not-directory", "the selected vault is not a directory", source=source))
        else:
            stages.append(_stage("vaultSelected", "ok", source=source))

    if not vault_ok:
        stages.append(_stage("scaffold", "skipped", "requires-vault"))
    else:
        wiki, root_index = vault / "wiki", vault / "wiki/index.md"
        if _symlinked(wiki, root_index):
            stages.append(_stage("scaffold", "blocked", "wiki-unsafe", "wiki/ or wiki/index.md is a symlink"))
        elif os.path.exists(wiki) and not os.path.isdir(wiki):
            stages.append(_stage("scaffold", "blocked", "wiki-not-directory", "wiki exists but is not a directory"))
        elif not os.path.isdir(wiki):
            stages.append(_stage("scaffold", "blocked", "wiki-missing", "wiki/ is missing"))
        elif not os.path.isfile(root_index):
            stages.append(_stage("scaffold", "blocked", "wiki-index-missing", "wiki/index.md navigation is missing"))
        else:
            stages.append(_stage("scaffold", "ok"))

    sync_owner = configured_sync_owner(config)
    external_owner = sync_owner in EXTERNAL_SYNC_OWNERS
    # "obsidian-git" keeps the stage exactly as it always was. An external or none vault is not synced by the
    # Obsidian Git plugin and keeps its state outside the vault, so none of the plugin, Git or exclusion checks apply.
    sync = ({"syncOwner": sync_owner, "appState": "not-applicable"} if external_owner
            else {"syncOwner": "obsidian-git", "appState": "not-probed"})
    obsidian_unsafe = (not external_owner and vault is not None
                       and (os.path.islink(vault / ".obsidian") or (os.path.exists(vault / ".obsidian") and not os.path.isdir(vault / ".obsidian"))))
    if not vault_ok:
        stages.append(_stage("workflow", "skipped", "requires-vault", **sync))
    elif external_owner:
        status, reason, detail = "ok", None, ("configured; the vault is synced outside the package and its state lives outside the vault"
                                              if sync_owner == "external" else "configured; the vault is local-only and its state lives outside the vault")
        if config_error:
            status, reason, detail = "blocked", invalid, "the selected config is invalid"
        elif configured is not None and configured != vault:
            status, reason, detail = "blocked", "config-selects-other-vault", "the config selects a different vault"
        elif not config_exists:
            status, reason, detail = "blocked", "config-missing", "no integration config exists yet"
        elif configured is None:
            status, reason, detail = "blocked", "config-vault-null", "the config does not select a vault"
        elif disagreement := state_agreement(config, vault):
            status, reason, detail = "blocked", disagreement.partition(":")[0], disagreement.partition(":")[2].strip()
        stages.append(_stage("workflow", status, reason, detail, **sync))
    else:
        obsidian = vault / ".obsidian"
        plugin = obsidian / "plugins/obsidian-git"
        exclusions = checks["cacheExclusions"]
        status, reason, detail = "ok", None, "configured; Obsidian Git schedules sync independently and its app state is not probed"
        # Order follows setup: blockers that refuse any preview, then the
        # operator-installed plugin that configuration apply requires, then config.
        if obsidian_unsafe or _symlinked(obsidian / "plugins", plugin, plugin / "manifest.json", obsidian / "community-plugins.json"):
            status, reason, detail = "unknown", "obsidian-settings-unsafe", "Obsidian settings are symlinked or not a directory; setup refuses them"
        elif config_error:
            status, reason, detail = "blocked", invalid, "the selected config is invalid"
        elif configured is not None and configured != vault:
            status, reason, detail = "blocked", "config-selects-other-vault", "the config selects a different vault"
        elif problems := obsidian_git_diagnostics(vault):
            status, reason, detail = "blocked", problems[0][0], problems[0][1]
        elif not config_exists:
            status, reason, detail = "blocked", "config-missing", "no integration config exists yet"
        elif configured is None:
            status, reason, detail = "blocked", "config-vault-null", "the config does not select a vault"
        elif disagreement := state_agreement(config, vault):
            # Only reachable with an external layout marker under sync.owner "obsidian-git": package writes are refused.
            status, reason, detail = "blocked", disagreement.partition(":")[0], disagreement.partition(":")[2].strip()
        elif not deps["git"]:
            status, reason, detail = "blocked", "git-missing", "git is not installed"
        elif not exclusions.get("applicable") or exclusions.get("parentWorktree"):
            status, reason, detail = "blocked", "vault-not-git-worktree", "no Git repository at the vault root"
        elif not exclusions.get("effective"):
            status, reason, detail = "blocked", "cache-exclusions-ineffective", exclusions.get("detail")
        elif exclusions.get("tracked"):
            status, reason, detail = "blocked", "derived-state-tracked", "derived state is already tracked in Git"
        stages.append(_stage("workflow", status, reason, detail, **sync))

    lifecycle = checks["lifecycle"]
    if not vault_ok:
        stages.append(_stage("pendingContent", "skipped", "requires-vault"))
    elif lifecycle.get("state") == "unavailable":
        stages.append(_stage("pendingContent", "unknown", "lifecycle-state-unreadable", lifecycle.get("error")))
    elif lifecycle.get("pending"):
        stages.append(_stage("pendingContent", "pending", "lifecycle-pending", f"{lifecycle.get('count', 0)} captured page(s) await finalization"))
    else:
        stages.append(_stage("pendingContent", "ok"))

    retrieval = checks["retrieval"]
    retrieval_state, retrieval_reason = _retrieval_code(retrieval, vault) if vault_ok else ("unavailable", None)
    if not vault_ok:
        stages.append(_stage("pendingRetrieval", "skipped", "requires-vault"))
    elif retrieval_state == "ready":
        stages.append(_stage("pendingRetrieval", "ok"))
    else:
        stages.append(_stage("pendingRetrieval", "unknown" if retrieval_state == "unknown" else "pending", retrieval_reason, retrieval.get("reason")))

    first = next((stage for stage in stages if stage["status"] != "ok"), None)
    # Setup previews refuse a symlinked config path or Obsidian settings directory,
    # an invalid config, or one selecting another vault; surface that blocker
    # instead of suggesting a preview that cannot run.
    preview_blocker = ("config-path-unsafe" if symlinked_config_component(config_file) is not None else
                       "obsidian-settings-unsafe" if obsidian_unsafe else
                       "wiki-not-directory" if vault is not None and os.path.exists(vault / "wiki") and not os.path.isdir(vault / "wiki") else
                       "git-missing" if not deps["git"] and not external_owner else
                       invalid if config_error else
                       "config-selects-other-vault" if configured is not None and configured != vault else None)
    actions: list[dict[str, Any]] = []
    for code in ([first["reason"]] if first else []) + package_problems:
        suggested = _next_actions(code, vault, config_file, sync_owner)
        if preview_blocker and any(action["code"] in {"preview-scaffold", "preview-configure"} for action in suggested):
            suggested = _next_actions(preview_blocker, vault, config_file, sync_owner)
        for action in suggested:
            if all(action["code"] != existing["code"] for existing in actions):
                actions.append(action)
    unfinished = checks.get("batches", {}).get("unfinished")
    if saved.get("problem") and unfinished:
        # The repair changes the config bytes, so recovery comes first; doctor names the next batch afterwards.
        actions.insert(0, _recover_batch_action(vault, config_file, unfinished[0]["batchId"]))
    actions = actions[:3]

    # Capabilities describe local availability only; optional gaps never mark
    # local Markdown reads or BM25 search as broken.
    if saved.get("problem"):
        base = "saved-python-unusable"
    elif not deps["pythonSupported"]:
        base = "python-unsupported"
    elif vault is None:
        base = "no-vault"
    elif not vault_ok:
        base = "vault-missing" if not os.path.exists(vault) else "vault-not-directory"
    elif not wiki_ok:
        base = ("wiki-unsafe" if os.path.islink(vault / "wiki") else
                "wiki-not-directory" if os.path.exists(vault / "wiki") else "wiki-missing")
    else:
        base = None

    def gated(name: str, *requirements: tuple[bool, str], detail: str | None = None, **extra: Any) -> dict[str, Any]:
        if base:
            return _capability("unavailable", base, None, name)
        missing = next((code for present, code in requirements if not present), None)
        return _capability("unavailable" if missing else "ready", missing, detail, name, **extra)

    if base:
        lexical = _capability("unavailable", base, None, "lexicalSearch")
    else:
        lexical = _capability(retrieval_state, retrieval_reason,
                              None if retrieval_state == "ready" else "search falls back to generated wiki/index.md navigation when the index cannot answer",
                              "lexicalSearch")
    cache_path, cache_unsafe = state_location(vault, SEMANTIC_CACHE, "retrieval") if vault is not None else (None, None)
    if base:
        semantic = _capability("unavailable", base, None, "semanticRerank")
    elif retrieval_state != "ready":
        semantic = _capability(retrieval_state, retrieval_reason, "hybrid search fuses with the BM25 index", "semanticRerank")
    elif cache_unsafe or os.path.islink(cache_path):
        semantic = _capability("unavailable", "semantic-cache-unsafe", None, "semanticRerank")
    elif not os.path.isfile(cache_path):
        semantic = _capability("unavailable", "semantic-cache-missing", "optional; BM25 search is unaffected", "semanticRerank")
    else:
        measured = "semanticCoverage" not in checks["depth"]["skipped"]
        try:
            coverage = RETRIEVAL_MODULE.semantic_cache_coverage(vault) if measured else None
        except (OSError, ValueError):
            coverage = None
        if coverage and coverage["indexed"] < coverage["total"]:
            semantic = _capability("stale", "semantic-cache-stale",
                                   f"cache covers {coverage['indexed']}/{coverage['total']} pages ({coverage['stale']} stale or incompatible, "
                                   f"{coverage['missing']} not indexed); the rest is BM25-only in --hybrid; rebuild with build --semantic-chunks",
                                   "semanticRerank", coverage=coverage)
        else:
            detail = f"cache present; {SERVICE_NOT_PROBED}; --hybrid keeps BM25 results on failure"
            semantic = _capability("supported", "service-not-probed",
                                   detail if coverage else f"{COVERAGE_UNKNOWN_DETAIL if measured else COVERAGE_SKIPPED_DETAIL}; {detail}",
                                   "semanticRerank", coverage=coverage)
    checks["schemaVersion"] = DOCTOR_SCHEMA_VERSION
    checks["capabilities"] = {
        "lexicalSearch": lexical,
        "spanReads": gated("spanReads"),
        "sectionReads": gated("sectionReads", (markdown_it, "markdown-it-missing")),
        "evidenceReport": gated("evidenceReport", (deps["pyyaml"], "pyyaml-missing"), (markdown_it, "markdown-it-missing")),
        "reviewedWrites": gated("reviewedWrites", (config_error is None, invalid), (deps["pyyaml"], "pyyaml-missing")),
        "sourceChecks": gated("sourceChecks", (config_error is None, invalid), (deps["pyyaml"], "pyyaml-missing"),
                              detail=None if deps["git"] else "source-history needs git; source-check does not",
                              limitations=[] if deps["git"] else ["git-missing"]),
        "semanticRerank": semantic,
    }
    checks["readiness"] = {"stage": first["name"] if first else "ready", "reason": first["reason"] if first else None,
                           "stages": stages, "nextActions": actions}
    # Opt-in prompt-time recall only reads the existing BM25 index, so it is ready
    # exactly when search is; an invalid value disables it without invalidating config.
    recall = auto_recall_settings(config if config_error is None else None)
    recall["ready"] = recall["enabled"] and bool(retrieval["ready"])
    recall["reason"] = (recall["error"] if not recall["valid"] else
                        None if not recall["enabled"] or recall["ready"] else retrieval["reason"])
    # The reviewed actions for a not-ready retrieval reason (the build), independent of which stage
    # is first overall, so session start can say what to run.
    recall["nextActions"] = (_next_actions(retrieval_reason, vault, config_file)
                             if recall["enabled"] and not recall["ready"] and vault_ok else [])
    checks["autoRecall"] = recall
    checks["semantic"] = semantic_report(config if config_error is None else None, vault if vault_ok else None)
    checks["pi"] = pi_tool_settings(config if config_error is None else None)
    checks["connect"] = connect_state(config_file)
    checks["sync"] = sync_report(config, config_error, vault if vault_ok else None, online_only)
    return checks


def sync_report(config: dict[str, Any] | None, config_error: str | None, vault: Path | None,
                online_only: dict[str, Any] | None = None) -> dict[str, Any]:
    """Doctor's additive `sync` section: the configured owner, the state layout the vault resolves to, and advisories.

    Read-only: it lists and reads, and never repairs or deletes. The advisories are `orphaned-state` (state
    directories whose recorded vault path was not found) and, for an external or none vault,
    `legacy-vault-meta-present` (package-derived state still under `<vault>/.vault-meta`, unused by this mode),
    and `state-root-unsafe` (an obsidian-git vault whose state root is symlinked, not a directory or unreadable; it
    never depends on that root, so this is only advice). For `external` only, `conflict-copies` and (macOS)
    `online-only-pages` come from `drive_hygiene` (stat only, no page is opened); `doctor` passes the online-only result
    it collected before its deep freshness check, which does open pages.
    """
    settings = sync_settings(config)
    owner = settings["owner"]
    layout_kind = directory = marker = agreement = None
    advisories: list[dict[str, Any]] = []
    state_module = None
    try:
        state_module = load_state_layout()
    except (OSError, ImportError, SyntaxError):
        pass
    if vault is not None and settings["valid"]:
        agreement = state_agreement(config, vault)
    if vault is not None and state_module is not None:
        try:
            layout = state_module.resolve(vault)
            layout_kind, directory = layout.kind, str(layout.root)
            marker = str(layout.marker) if layout.marker else None
        except state_module.StateRootUnsafe as exc:
            if owner in EXTERNAL_SYNC_OWNERS:
                agreement = agreement or str(exc)
            else:
                advisories.append({"code": "state-root-unsafe", "detail": f"{exc}; sync.owner is \"{owner}\", which keeps state in the vault "
                                   "and does not use the state root, so nothing is refused (it would be for external or none)"})
        except state_module.StateLayoutError as exc:
            agreement = agreement or str(exc)
    if state_module is not None:
        orphans = state_module.orphaned_state()
        if orphans["orphaned"] or orphans["symlinked"]:
            advisories.append({
                "code": "orphaned-state", "directory": orphans["directory"], "entries": orphans["orphaned"],
                "symlinked": orphans["symlinked"], "unreadable": orphans["unreadable"], "truncated": orphans["truncated"],
                "detail": (f"{len(orphans['orphaned'])} external state director{'y' if len(orphans['orphaned']) == 1 else 'ies'} whose recorded vault path was not found "
                           "(moved, renamed, or on an unmounted drive)"
                           + (f"; {len(orphans['symlinked'])} symlinked entr{'y was' if len(orphans['symlinked']) == 1 else 'ies were'} not followed" if orphans["symlinked"] else "")
                           + "; doctor never removes them, and the owner should delete one only after confirming its vault is gone. If a vault moved "
                           "and you are switching it back to obsidian-git, pass its previous path as setup --moved-from")})
        if owner in EXTERNAL_SYNC_OWNERS and vault is not None:
            legacy = state_module.legacy_vault_meta(vault)
            if legacy:
                advisories.append({
                    "code": "legacy-vault-meta-present", "directory": str(vault / ".vault-meta"), "entries": legacy,
                    "detail": f"sync.owner is \"{owner}\", so package-derived state under .vault-meta ({', '.join(legacy)}) is unused by this mode "
                              "and may be removed by the owner; doctor does not touch it (lint-allowlist.* is yours and is ignored)"})
    if owner == "external" and vault is not None:
        conflicts = drive_hygiene.conflict_copies(vault)
        if conflicts["entries"]:
            advisories.append({
                "code": "conflict-copies", "entries": [page for page in conflicts["entries"] if _may_name(vault, page)], "truncated": conflicts["truncated"],
                "detail": f"{conflicts['count']} page(s) look like cloud-drive conflict copies (\"page (1).md\" beside an existing \"page.md\")"
                          + (f"; only the first {len(conflicts['entries'])} were considered for the list" if conflicts["truncated"] else "")
                          + "; pages excluded from retrieval or unreadable are counted but not named; the owner should reconcile each copy with its base page and delete the copy (doctor never does)"})
        offline = online_only if online_only is not None else drive_hygiene.online_only_pages(vault)
        if offline and offline["entries"]:
            advisories.append({
                "code": "online-only-pages", "count": offline["count"], "entries": [page for page in offline["entries"] if _may_name(vault, page)], "truncated": offline["truncated"],
                "detail": f"{offline['count']} page(s) are online-only placeholders that search and reads cannot use until downloaded"
                          + (f"; only the first {len(offline['entries'])} were considered for the list" if offline["truncated"] else "")
                          + "; pages excluded from retrieval or unreadable are counted but not named; mark the vault folder \"Available offline\" in Google Drive for desktop (doctor lists them from file metadata, but its "
                            "freshness check reads page contents, so it can trigger the download of an online-only file)"})
    return {"owner": owner, "valid": settings["valid"], "error": settings["error"],
            "stateLayout": {"kind": layout_kind, "directory": directory, "marker": marker, "agreement": agreement},
            "advisories": advisories}


def connect_state(config_file: Path) -> dict[str, Any]:
    """Read-only `connect` wiring state (connected, stale, absent, manual-only, advisory newer-package-available); suggestions are never run."""
    state = load_source("wiki_cli_connect", str(Path(__file__).with_name("connect.py"))).status(config_file)
    cli = str(PACKAGE_ROOT / "scripts/obsidian-second-brain.py")
    broken = {"interpreter-missing", "interpreter-unsuitable"}

    def reconnect(name: str, agent: dict[str, Any]) -> list[str]:
        codes = {reason["code"] for reason in agent["reasons"]}
        # Keep the recorded interpreter and node while they still work, so the repair does not silently switch environments.
        return ([sys.executable, cli, "connect", name]
                + (["--python", agent["interpreter"]] if not broken & codes else [])
                + (["--node", agent["node"]] if "node-missing" not in codes and os.access(agent["node"], os.X_OK) else []))

    def selection(agent: dict[str, Any]) -> dict[str, str]:
        """The config this agent's reconnect selects: its own pinned profile, else never one it was not pinned to."""
        if "pinnedProfile" in agent:
            return {PROFILE_ENV: agent["pinnedProfile"], "OBSIDIAN_AGENT_CONFIG": agent["pinnedConfig"]}
        if not os.environ.get(PROFILE_ENV, "").strip():
            return {"OBSIDIAN_AGENT_CONFIG": str(config_file)}
        # A blank profile counts as unset, so the reconnect does not pin the profile this run happens to use.
        return {PROFILE_ENV: "", "OBSIDIAN_AGENT_CONFIG": agent.get("pinnedConfig") or str(profile_config_path(DEFAULT_PROFILE))}

    def repair(name: str, agent: dict[str, Any]) -> dict[str, Any]:
        profile = agent.get("pinnedProfile")
        if profile is not None and not os.path.isfile(agent["pinnedConfig"]):
            # Reconnecting to the deleted profile is refused: offer the removal, which selects no profile.
            return _action("reconnect-agent", f"Profile {profile}, which {name} is pinned to, does not exist: create it again with "
                           f"`setup --profile {profile} --vault <vault> --configure --sync-owner <owner>` and reconnect, or preview "
                           "removing the connection and apply its plan hash.", "doctor-and-stale-connections",
                           [sys.executable, cli, "connect", name, "--remove"], doc=AGENTS_DOC, review=True,
                           env={PROFILE_ENV: "", "OBSIDIAN_AGENT_CONFIG": str(profile_config_path(DEFAULT_PROFILE))})
        return _action("reconnect-agent", f"Preview the reviewed reconnect for {name}; it repairs the stale wiring only after you apply its plan hash.",
                       "doctor-and-stale-connections", reconnect(name, agent), doc=AGENTS_DOC, env=selection(agent), review=True)

    state["nextActions"] = [
        repair(name, agent) for name, agent in state["agents"].items() if agent["state"] == "stale"
    ] + [
        _action("reconnect-newer-package", f"A newer package than the one {name} runs is installed here; preview a reconnect with this install (advisory, nothing is broken).",
                "doctor-and-stale-connections", reconnect(name, agent), doc=AGENTS_DOC, env=selection(agent), review=True)
        for name, agent in state["agents"].items() if agent["state"] == "newer-package-available"]
    return state


def format_action(action: dict[str, Any]) -> str:
    """Render a suggestion for humans; it is never executed by doctor."""
    if action["argv"]:
        prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in sorted((action.get("env") or {}).items()))
        return (prefix + " " if prefix else "") + shlex.join(action["argv"])
    return f"see {action['doc']}"


def print_next_actions(actions: list[dict[str, Any]]) -> None:
    for action in actions:
        flags = ", ".join(flag for flag, on in (("manual", action["manual"]), ("writes", action["mutates"]),
                                                 ("review first", action["requiresReview"])) if on)
        print(f"Next: {action['summary']}" + (f" [{flags}]" if flags else ""))
        print(f"  {format_action(action)}")


class SetupError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _unfinished_batch_warnings(config_file: Path, vault: Path) -> list[str]:
    """One warning per vault (the one set up, and the one the config selects now) that has a batch to recover first."""
    previous, error = load_config(config_file)
    configured = None if error else _configured_vault(previous)
    warnings = []
    for root in dict.fromkeys(item for item in (vault, configured) if item):
        try:
            unfinished = load_source("wiki_cli_batch", str(Path(__file__).with_name("wiki_batch.py"))).batch_status(root)["unfinished"]
        except (ImportError, OSError, ValueError, TypeError, RuntimeError):
            continue  # doctor reports an unreadable journal directory
        if unfinished:
            command = format_action(_recover_batch_action(root, config_file, unfinished[0]["batchId"]))
            warnings.append(f"a reviewed batch is unfinished in {root} and no longer recovers once this plan changes the config; "
                            f"first run: {command}")
    return warnings


def setup(vault_arg: str, configure: bool, apply: bool, confirm: str | None, sync_owner: str | None = None,
          python: str | None = None, moved_from: str | None = None, replace_record: bool = False) -> dict[str, Any]:
    """Preview or apply one reviewed bootstrap phase, then report doctor readiness.

    Plan generation, hashing and apply are bootstrap-vault.py's own functions, so
    plan hashes agree with a direct bootstrap invocation for the same inputs.
    Raises SetupError for refusals; never runs a suggested next action.
    """
    bootstrap = load_source("wiki_cli_bootstrap", str(Path(__file__).with_name("bootstrap-vault.py")))
    vault = Path(vault_arg).expanduser().resolve()
    config_file = bootstrap.config_path(vault if configure else None)
    try:
        bootstrap.require_sync_owner(config_file, configure, sync_owner, vault)
        plan = bootstrap.plan_for(vault, config_file, configure=configure, sync_owner=sync_owner, python=python,
                                  moved_from=moved_from, replace_record=replace_record)
    except (OSError, ValueError) as exc:
        raise SetupError(getattr(exc, "code", "setup-refused"), str(exc)) from exc
    plan_hash = bootstrap.digest(plan)
    warnings = []
    if configure and not apply and any(Path(write["path"]) == config_file for write in plan["writes"]):
        warnings = _unfinished_batch_warnings(config_file, Path(plan["vault"]))
    applied_extra: dict[str, Any] = {}
    if apply:
        if confirm != plan_hash:
            raise SetupError("stale-plan", f"stale or unconfirmed plan; preview again (hash {plan_hash})")
        try:
            applied_extra = bootstrap.apply_plan(plan)
        except (OSError, ValueError) as exc:
            raise SetupError(getattr(exc, "code", "setup-refused"), str(exc)) from exc
    config, error = load_config(config_file)
    if configure and not apply and not error and sync_owner in EXTERNAL_SYNC_OWNERS:
        # Judge the previewed owner: the Obsidian Git checks of the current one do not apply to it.
        config = {**(config or {}), "sync": {**((config or {}).get("sync") or {}), "owner": sync_owner}}
    readiness = dict(doctor(config_file, config, error, vault)["readiness"])
    next_actions = readiness.pop("nextActions")
    return {"operation": "setup", "phase": "configure" if configure else "scaffold",
            "mode": "apply" if apply else "preview", "planHash": plan_hash,
            "plan": bootstrap.public_preview(plan, config_file), "applied": apply,
            **applied_extra, **({"requestedSyncOwner": sync_owner} if sync_owner else {}),
            **({"requestedSwitchOptions": options} if (options := (
                (["--moved-from", str(Path(moved_from).expanduser().absolute())] if moved_from else [])
                + (["--replace-ownership-record"] if replace_record else []))) else {}),
            **({"warnings": warnings} if warnings else {}),
            "readiness": readiness, "nextActions": next_actions}


def print_setup(output: dict[str, Any]) -> None:
    plan = output["plan"]
    print(f"Setup {output['phase']} {output['mode']}: {plan['vault']}")
    print(f"Plan hash: {output['planHash']}")
    for directory in plan["directories"]:
        print(f"Create directory: {directory}")
    for write in plan["writes"]:
        print(f"Write: {write['path']}" + (" (private content bound to the plan hash)" if write.get("privateContentBoundToPlanHash") else ""))
    if plan.get("python"):
        print(f"Python interpreter: {plan['python']}")
    for warning in output.get("warnings", []):
        print(f"Warning: {warning}")
    for label, differences in (("Config", plan["configDifferences"]), ("Obsidian Git setting", plan["profileDiffs"])):
        for key, change in differences.items():
            print(f"{label} {key}: {json.dumps(change['from'], ensure_ascii=False)} -> {json.dumps(change['to'], ensure_ascii=False)}")
    for rule in plan["ignoreDiffs"]:
        print(f"Ignore rule: {rule}")
    for message in plan["ignoreDiagnostics"]:
        print(f"Note: {message}")
    owner = plan.get("syncOwner")
    if owner:
        print(f"Sync owner: {owner['owner']} (state outside the vault: {owner['stateDirectory']}; marker {owner['markerAction']})")
        if plan.get("filesystemProbe"):
            print(f"Filesystem probe: {plan['filesystemProbe']['directory']} ({plan['filesystemProbe']['note']})")
        if plan.get("ownershipJournalCopy"):
            copy = plan["ownershipJournalCopy"]
            print(f"Copy ownership journal (original kept): {copy['source']} -> {copy['destination']} (sha256 {copy['sha256']})")
        if output.get("filesystemProbe"):
            print(f"Filesystem probe passed: {output['filesystemProbe']['allOk']}")
        print("Obsidian Git: not used (sync.owner is " + owner["owner"] + "); nothing under .obsidian is read or written")
    else:
        if switch := plan.get("switch"):
            print_switch(switch, output["applied"])
        print("Obsidian Git: " + ("installed and enabled" if plan["pluginReady"] else "not ready (" + "; ".join(plan["pluginDiagnostics"]) + ")"))
    if not plan["directories"] and not plan["writes"]:
        print("No changes planned.")
    if output["applied"]:
        print(f"Applied {output['phase']} plan {output['planHash']}")
    elif output["phase"] == "configure" and plan["pluginReady"] is False:
        print("Configuration apply requires Obsidian Git installed and enabled; install/enable it, then preview again.")
    elif plan["directories"] or plan["writes"]:
        # Name the planned interpreter: applying without this run's PYTHON must reach the same plan.
        argv = ["obsidian-second-brain", "setup", "--vault", plan["vault"]] + (
            ["--python", plan["python"], "--configure"] if output["phase"] == "configure" else [])
        if output.get("requestedSyncOwner"):
            argv += ["--sync-owner", output["requestedSyncOwner"]]
        argv += output.get("requestedSwitchOptions", [])
        # The hash binds the selected config, so keep the same selection when applying.
        # Print it absolute (as bootstrap resolves it) so the hint works from any cwd.
        selected = os.environ.get("OBSIDIAN_AGENT_CONFIG")
        if selected:
            selected = str(Path(selected).expanduser().absolute())
        prefix = f"OBSIDIAN_AGENT_CONFIG={shlex.quote(selected)} " if selected is not None else ""
        if profile_name():
            prefix = env_prefix(selection_env(profile_config_path(profile_name())))
        print(f"Review, then apply exactly this plan: {prefix}{shlex.join(argv + ['--apply', '--confirm', output['planHash']])}")
    readiness = output["readiness"]
    print(f"Stage: {readiness['stage']}" + (f" ({readiness['reason']})" if readiness["reason"] else ""))
    print_next_actions(output["nextActions"])


def print_switch(switch: dict[str, Any], applied: bool) -> None:
    print(f"Sync owner: {switch['from']} -> obsidian-git (state directory: {switch['stateDirectory']})")
    if switch["movedFrom"]:
        print(f"Moved vault: previously {switch['movedFrom']}")
    record = switch["ownershipRecord"]
    for label in ("source", "destination"):
        item = record[label]
        detail = (f"sha256 {item['sha256']}; {len(item['entries'])} entries: {', '.join(item['entries'][:10])}"
                  if item["sha256"] else "none")
        print(f"Ownership record {label}: {item['path']} ({detail})")
    print(f"Ownership record action: {record['action']}" + (f"; backup: {record['backup']}" if record.get("backup") else ""))
    for path in switch["retire"]:
        print(f"{'Retired' if applied else 'Retire (rename aside)'}: {path}")
    print(f"Stays in the state directory: {', '.join(switch['kept']) or 'nothing else'} ({switch['keptNote']})")
    print(switch["searchIndex"][0].upper() + switch["searchIndex"][1:])
    for warning in switch["warnings"]:
        print(f"Warning: {warning}")


def lifecycle_freshness(vault: Path, retry: dict[str, Any] | None = None) -> str | None:
    """Return a blocking lifecycle state, or None when no work is pending."""
    try:
        retry = LIFECYCLE_MODULE.retrieval_status(vault) if retry is None else retry
        if retry.get("error"):
            return "unknown"
        if retry.get("pending"):
            return "pending-refresh"
        _, state_path, _ = LIFECYCLE_MODULE.layout(vault, False)
        if os.path.exists(state_path) and LIFECYCLE_MODULE.load_state(state_path, vault)["pending"]:
            return "pending-content"
        return None
    except (OSError, ValueError, KeyError, TypeError, LIFECYCLE_MODULE.LifecycleError):
        return "unknown"


def freshness(data: dict[str, Any], vault: Path, *, deep: bool = False) -> str:
    """Doctor verifies every hash; prompt-time reads hash changed fingerprints only."""
    try:
        state = lifecycle_freshness(vault)
        if state:
            return state
        if (data.get("projectionScheme") != INDEX_MODULE.projection.SCHEME
                or data.get("policyScheme") != retrieval_policy.SCHEME):
            return "stale-projection"
        return INDEX_MODULE.source_freshness(vault, data, deep=deep)
    except (OSError, ValueError, KeyError, TypeError, LIFECYCLE_MODULE.LifecycleError):
        return "unknown"


def read_reference(vault: Path, page: str, view: str, start: int, end: int, expected_source: str, metadata_budget=None, recall_assessments=None, recall_budget=None) -> dict[str, Any] | None:
    """Attach a ref only when its safely-opened snapshot is the excerpt's source.

    None means the live page no longer allows this use: the caller must drop the result."""
    try:
        raw, digest = READS_MODULE.read_snapshot(vault, page)
        source = raw.decode("utf-8", errors="replace")
        permitted = retrieval_policy.discoverable if recall_assessments is None else retrieval_policy.recallable
        if not permitted(source):
            return None
        if source != expected_source or not 0 <= start <= end <= len(source):
            return {}
        reference = {"sourceHash": digest, "readRef": {"page": page, "expectedHash": digest,
                     "view": view, "start": start, "end": end}}
        if recall_assessments is not None:
            try:
                if recall_budget.version is None and metadata_budget.version is not None:
                    recall_budget.version = metadata_budget.version
                recall_assessments[(page, digest)] = search_lifecycle.recall_assessment(source, budget=recall_budget, page=page, vault=vault)
                if metadata_budget.version is None and recall_budget.version is not None:
                    metadata_budget.version = recall_budget.version
            except Exception:
                recall_assessments[(page, digest)] = None
        try:
            lifecycle = search_lifecycle.declarations(vault, page, source, budget=metadata_budget, replacements=recall_assessments is None)
            if lifecycle:
                reference["lifecycle"] = lifecycle
        except (OSError, ValueError, UnicodeError, OverflowError, RecursionError):
            # A malformed declaration must not discard an otherwise valid readRef.
            pass
        return reference
    except (OSError, ValueError):
        return {}


def _search_index_identity(index: Path) -> tuple[int, ...] | None:
    try:
        info = index.lstat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except FileNotFoundError:
        return None


def _semantic_failure(exc: Exception) -> str:
    """fallbackReason for an exception raised while contacting the loopback service or reading its cache."""
    if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
        return "timeout"
    return "endpoint-unavailable" if isinstance(exc, OSError) else "semantic-error"


class _HybridDeadline(BaseException):
    """Not caught by embedding error handlers or auto-recall's ordinary exception handlers."""


@contextmanager
def _hybrid_deadline(seconds: float):
    # Never displace a caller's timer (notably auto-recall's). Only CLI/bridge opt in.
    if (not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread()
            or signal.getitimer(signal.ITIMER_REAL)[0] > 0):
        raise RuntimeError("hybrid deadline unavailable: unsupported thread/platform or existing alarm")
    previous = signal.getsignal(signal.SIGALRM)
    def expired(_signum, _frame):
        raise _HybridDeadline()
    signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def search(vault: Path | None, query: str, limit: int, hybrid: bool | None = None,
           ollama_url: str | None = None, ollama_model: str | None = None,
           timeout: float | None = None, config: dict[str, Any] | None = None,
           prompt_profile: str | None = None, *, fresh_only: bool = False, deadline_alarm: bool = False,
           answer_window: bool = False, filters: dict | None = None, _recall_assessments=None, _recall_snapshot=None) -> dict[str, Any]:
    """BM25 search, hybrid with cached semantic chunks when requested or, by default, when `features.semantic`
    is enabled in ``config`` (and the cache's model identity verifies). An explicit ``hybrid`` wins either way.

    ``ollama_url``, ``ollama_model``, ``timeout`` and ``prompt_profile`` default to `features.semantic`; an
    explicit value wins. A BM25-only answer names its reason in ``fallbackReason``."""
    filters = retrieval_filters.validate(filters)
    semantic_config = semantic_settings(config)
    options = semantic_profiles.resolve(semantic_config, url=ollama_url, model=ollama_model, timeout=timeout, profile=prompt_profile)
    wants_hybrid = options["enabled"] if hybrid is None else hybrid
    response: dict[str, Any] = {"query": query, "vault": str(vault) if vault else None, "results": [], "fallback": "navigation", "freshness": "unavailable"}
    if vault is None:
        response["reason"] = "no vault selected"
        if filters:
            response["filterError"] = response["reason"]
        return response
    if len(query) > RETRIEVAL_MODULE.MAX_QUERY_CHARS:
        response["reason"] = f"query exceeds {RETRIEVAL_MODULE.MAX_QUERY_CHARS} characters"
        if filters:
            response["filterError"] = response["reason"]
        return response
    retry = LIFECYCLE_MODULE.retrieval_status(vault)
    response["retrievalPending"] = retry.get("pending")
    response["retrievalRetry"] = retry
    index, unsafe_state = state_location(vault, DEFAULT_INDEX, "retrieval")
    response["index"] = str(index)
    lifecycle_state = lifecycle_freshness(vault, retry) if fresh_only else None
    if lifecycle_state:
        response["freshness"] = lifecycle_state
        return response
    try:
        if unsafe_state or os.path.islink(index):
            raise ValueError(unsafe_state or "retrieval cache path contains a symlink")
        index_identity = _search_index_identity(index)
        date_match = INDEX_MODULE.projection.date_match(query)
        data = INDEX_MODULE.load_index(index, historical=True) if date_match else INDEX_MODULE.load_index(index)
        predicate = retrieval_filters.VerifiedPredicate(vault, filters, data["sourceHashes"]) if filters else None
        semantic = []
        semantic_error = None
        fallback_reason = None
        coverage: dict[str, int] = {}
        status: dict[str, Any] = {}
        if wants_hybrid and not date_match:
            try:
                # Only the configured model may follow the cache while a migration is pending; an explicit one never does.
                def candidates_with_semantics():
                    return RETRIEVAL_MODULE.semantic_candidates(
                        query, vault, options["url"], options["model"], options["timeout"], coverage, options["prompt"], status,
                        follow_cache=options["enabled"] and options["modelFromConfig"] and prompt_profile is None,
                        **({"page_filter": predicate} if predicate is not None else {}))
                if deadline_alarm:
                    with _hybrid_deadline(options["timeout"]):
                        semantic = candidates_with_semantics()
                else:
                    semantic = candidates_with_semantics()
                if not semantic:
                    semantic_error = "no current compatible semantic evidence (missing/stale cache or unverified installed model identity)"
                    fallback_reason = status.get("reason") or "cache-incompatible"
                    if options["modelFromConfig"] and prompt_profile is None and ollama_url is None:
                        semantic_error += "; ensure the configured model is installed, then run `build --semantic-chunks`"
                    elif fallback_reason in {"cache-incompatible", "cache-missing"}:
                        semantic_error += "; run `build --semantic-chunks` with matching model, profile and endpoint options, or retry without overrides"
                    else:
                        semantic_error += "; use the same model, profile and endpoint for build and search, or retry without overrides"
            except retrieval_filters.FilterError:
                raise
            except _HybridDeadline:
                semantic_error = "hybrid search deadline exceeded"
                fallback_reason = "timeout"
            except Exception as exc:
                semantic_error = str(exc)
                fallback_reason = _semantic_failure(exc)
        elif date_match and wants_hybrid:
            fallback_reason = "date-query"
        elif hybrid is False:
            fallback_reason = "not-requested"
        else:
            fallback_reason = "disabled"
            semantic_error = semantic_config["error"]
        # The page's own declaration, always judged on live text; automatic recall is stricter than search.
        permitted = retrieval_policy.discoverable if _recall_assessments is None else retrieval_policy.recallable

        def eligible_candidates(ranked):
            for page, score in ranked:
                relative = Path(page)
                if relative.is_absolute() or ".." in relative.parts or not relative.parts or relative.parts[0] != "wiki":
                    continue
                # Dates sort before truncation. Check only pages eligible for a
                # date promotion or selected for a result, not every year hit.
                if (date_match or INDEX_MODULE.eligible(vault / relative, vault)) and (predicate is None or predicate(page)):
                    yield page, score

        # Lazy, so an excluded page's slot is backfilled and no page after the last result is checked.
        groups = [eligible_candidates(ranked) for ranked in INDEX_MODULE.query_groups(data, query)]
        exact: set[str] = set()
        canonical: set[str] = set()
        if date_match:
            groups = [list(group) for group in groups]
            while True:
                exact, canonical = RETRIEVAL_MODULE.dated_matches(data, groups[0], query, date_match, vault)
                # An excluded note must not take the exact-date rank away from a visible one.
                hidden = {page for page in exact if not permitted(INDEX_MODULE.projection.read_source(vault / page))}
                if not hidden:
                    break
                groups[0] = [item for item in groups[0] if item[0] not in hidden]
            groups[0].sort(key=lambda item: (0 if item[0] in exact else 1 if item[0] in canonical else 2, -item[1], item[0]))
        candidates = itertools.chain(*groups)
        response["projection"] = data["projectionScheme"]
        response["view"] = "historical" if date_match else "current"
        safe = []
        metadata_budget = search_lifecycle.Budget()
        recall_budget = search_lifecycle.Budget() if _recall_assessments is not None else None

        def emit(item, view, start, end, source_text):
            # Checked on the quoted text here and on the live file in read_reference.
            if not permitted(source_text):
                return
            args = (vault, item["path"], view, start, end, source_text, metadata_budget)
            if _recall_assessments is not None:
                args += (_recall_assessments, recall_budget)
            reference = read_reference(*args)
            if reference is not None:
                item.update(reference)
                safe.append(item)
        result_limit = max(0, min(limit, 100))
        use_hybrid = bool(semantic and wants_hybrid and not date_match)
        if use_hybrid:
            candidates = list(candidates)
            lexical_rank = {page: rank for rank, (page, _) in enumerate(candidates, 1)}
            semantic_page_data = {}
            for page, score, _chunk_index, chunk in semantic:
                if page not in semantic_page_data:
                    semantic_page_data[page] = (score, chunk)
            ranked_pages, fused_data = RETRIEVAL_MODULE.fuse_ranks(candidates, semantic, status.get("scored"))
            fused = {page: value[0] for page, value in fused_data.items()}
            for page in ranked_pages:
                if len(safe) >= result_limit:
                    break
                rel = Path(page)
                source = vault / rel
                if not INDEX_MODULE.eligible(source, vault):
                    continue
                semantic_data = semantic_page_data.get(page)
                if semantic_data:
                    similarity, chunk = semantic_data
                    source_text = chunk["source"]
                    start, end = chunk["start"], chunk["end"]
                    display = RETRIEVAL_MODULE.semantic_display(query, chunk, answer_window)
                    line_start = READS_MODULE._line(source_text, start)
                    line_end = READS_MODULE._line(source_text, end - 1) if end > start else line_start
                    match_type = "hybrid" if page in lexical_rank else "semantic"
                    item = {"path": rel.as_posix(), "score": fused[page], "match": match_type,
                            "lineStart": line_start, "lineEnd": max(line_start, line_end),
                            "charStart": start, "charEnd": end, "semanticScore": similarity,
                            **display}
                    emit(item, "current", start, end, source_text)
                else:
                    source_text = INDEX_MODULE.projection.read_source(source)
                    excerpt, line_start, line_end = INDEX_MODULE.projection.excerpt(source_text, [x.casefold() for x in INDEX_MODULE.tokens(query)], max_chars=MAX_EXCERPT)
                    item = {"path": rel.as_posix(), "score": fused[page], "match": "bm25",
                            "lineStart": line_start, "lineEnd": line_end, "excerpt": excerpt}
                    lines = READS_MODULE._lines(source_text)
                    start = lines[line_start - 1][0]
                    end = lines[line_end - 1][1]
                    emit(item, "current", start, end, source_text)
        for page, score in ([] if use_hybrid or not result_limit else candidates):
            rel = Path(page)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] != "wiki":
                continue
            source = vault / rel
            if not INDEX_MODULE.eligible(source, vault):
                continue
            source_text = INDEX_MODULE.projection.read_source(source)
            excerpt, line_start, line_end = INDEX_MODULE.projection.excerpt(source_text, [x.casefold() for x in INDEX_MODULE.tokens(query)], historical=bool(date_match), iso_date=date_match.group() if date_match else None, max_chars=MAX_EXCERPT)
            match_type = "exact-date" if page in exact else "canonical-date-section" if page in canonical else "bm25"
            item = {"path": rel.as_posix(), "score": score, "match": match_type,
                    "lineStart": line_start, "lineEnd": line_end, "excerpt": excerpt}
            lines = READS_MODULE._lines(source_text)
            start = lines[line_start - 1][0]
            end = lines[line_end - 1][1]
            emit(item, "raw" if date_match else "current", start, end, source_text)
            # Test after emitting: pulling one more candidate would check a page nobody asked for.
            if len(safe) >= result_limit:
                break
        if predicate is not None:
            if any(item.get("sourceHash") != predicate.cache[item["path"]][1] for item in safe):
                raise retrieval_filters.FilterError("filtered source changed during search")
            predicate.verify_listings()
        # Validate the parsed snapshot only after ranking and reading excerpts. A cache
        # replacement/deletion makes reusing that snapshot unsafe even if sources match.
        freshness_state = freshness(data, vault)
        late_lifecycle = lifecycle_freshness(vault)
        if late_lifecycle:
            freshness_state = late_lifecycle
        if index_identity is None or _search_index_identity(index) != index_identity:
            freshness_state = "unknown"
        if fresh_only and "sourceHashes" in data and any(
            item.get("readRef") and item["readRef"]["expectedHash"] != data["sourceHashes"].get(item["path"])
            for item in safe
        ):
            freshness_state = "stale"
        if fresh_only and freshness_state not in {"current-by-hash", "current-by-stat"}:
            response["freshness"] = freshness_state
            return response
        if _recall_snapshot is not None:
            _recall_snapshot.update({"index": index, "identity": index_identity, "data": data})
        response.update({"results": safe, "fallback": ("hybrid" if use_hybrid else "bm25") if safe else "navigation",
                         "freshness": freshness_state, "reason": None if safe else "no indexed matches; use wiki/index.md navigation" if result_limit else "limit is 0, so no results were requested"})
        if semantic_error:
            response["semanticError"] = semantic_error
        if not use_hybrid:
            response["fallbackReason"] = fallback_reason
        if use_hybrid and status.get("serving"):
            response["semanticServing"] = {**status["serving"], "migrating": True}
        if coverage:
            response["semanticCoverage"] = coverage
        elif wants_hybrid and not date_match:
            response["semanticCoverage"] = None
            response["semanticCoverageReason"] = f"coverage unknown: {semantic_error or 'the eligible pages could not be listed'}"
    except retrieval_filters.FilterError as exc:
        response["filterError"] = str(exc)
        response["reason"] = f"filtered search unavailable ({exc}); no partial results"
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, OverflowError, json.JSONDecodeError) as exc:
        if filters:
            response["filterError"] = "filtered retrieval unavailable"
            response["reason"] = "filtered retrieval unavailable; check the search index and retry; no partial results"
        else:
            response["reason"] = f"retrieval unavailable ({exc}); use wiki/index.md navigation"
    return response


def recall_snapshot_state(vault, snapshot, *, whole_index=False):
    """Check the search generation; a whole-index scan is optional and query-local."""
    try:
        state = lifecycle_freshness(vault)
        if state:
            return state
        if _search_index_identity(snapshot['index']) != snapshot['identity']:
            return 'stale'
        if whole_index:
            state = freshness(snapshot['data'], vault)
            late = lifecycle_freshness(vault)
            if late:
                return late
            if _search_index_identity(snapshot['index']) != snapshot['identity']:
                return 'stale'
            return state
        return 'current-by-stat'
    except (OSError, ValueError, KeyError, TypeError):
        return 'unknown'


def recall_terminal_item(vault, query, source_item, snapshot, budget):
    ref = source_item['readRef']
    terminal = search_lifecycle.recall_terminal(vault, source_item['path'], ref['expectedHash'],
                                                snapshot['data']['sourceHashes'], budget=budget)
    if terminal is None:
        return None
    page, text, digest, assessment = terminal
    excerpt, line_start, line_end = INDEX_MODULE.projection.excerpt(
        text, [x.casefold() for x in INDEX_MODULE.tokens(query)], max_chars=MAX_EXCERPT)
    lines = READS_MODULE._lines(text)
    start, end = lines[line_start - 1][0], lines[line_end - 1][1]
    return {'path': page, 'lineStart': line_start, 'lineEnd': line_end, 'excerpt': excerpt,
            '_recallArchive': assessment.get('archive', False), 'readRef': {'page': page, 'expectedHash': digest, 'view': 'current', 'start': start, 'end': end}}


# Commands that main() hands to their own parser before the shared one is built.
COMMANDS_HELP = """commands with their own options (COMMAND --help):
  connect        wire another agent to the wiki
  index-adopt    adopt an existing generated index
  maintenance    advisory structural report
  evidence       reports on page IDs, dependencies and ledger claims
  changes        checkpoints and the pages changed since one
  review         advisory suggestions and their inbox
  source-review  guide through one source review
  export         copy selected pages to a new directory
  okf-upgrade    migrate the wiki to a newer OKF version
  mcp            start the stdio MCP server

--profile NAME with any command selects a named vault profile, as OBSIDIAN_AGENT_PROFILE does."""


def main() -> int:
    try:
        sys.argv[1:] = select_profile_option(sys.argv[1:])
        return run_command()
    except ProfileError as exc:
        if "--json" in sys.argv[1:]:
            print(json.dumps({"code": exc.code, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"obsidian-second-brain: {exc}", file=sys.stderr)
        return 1


SUBCOMMANDS = ("connect", "index-adopt", "review", "changes", "source-review", "export", "evidence", "maintenance", "okf-upgrade")


def run_command() -> int:
    class CliParser(argparse.ArgumentParser):
        def error(self, message: str) -> None:
            arguments = sys.argv[1:]
            # Options may precede the command. Skip their values so a path or
            # search query named "read"/"outline" cannot select the error format.
            remaining = iter(arguments)
            command = None
            for argument in remaining:
                if argument == "--":
                    command = next(remaining, None)
                    break
                option, separator, _ = argument.partition("=")
                action = self._option_string_actions.get(option)
                if action is not None:
                    if action.nargs != 0 and not separator:
                        next(remaining, None)
                elif not argument.startswith("-"):
                    command = argument
                    break
            if "--json" in arguments:
                if command in {"read", "outline"}:
                    code = "invalid-read"
                else:
                    code = "invalid-arguments"
                print(json.dumps({"code": code, "error": message}, ensure_ascii=False))
                raise SystemExit(2)
            super().error(message)

    # A selected profile that cannot be used refuses every command; setup and doctor handle their own below.
    if sys.argv[1:2] and sys.argv[1] in SUBCOMMANDS and not {"-h", "--help"} & set(sys.argv[1:]) and profile_name():
        default_config_path()
    if sys.argv[1:2] == ["connect"]:
        # `connect` takes several agent names and its own options, so it parses its own arguments
        # and must be the first argument; the shared parser below does not accept them.
        return load_source("wiki_cli_connect", str(Path(__file__).with_name("connect.py"))).main(sys.argv[2:])
    if sys.argv[1:2] == ["index-adopt"]:
        module = load_source("wiki_cli_index_adopt", str(Path(__file__).with_name("index_adopt.py")))
        return module.main(sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault)
    if sys.argv[1:2] == ["review"]:
        return load_source("wiki_cli_review", str(Path(__file__).with_name("wiki_review.py"))).main(
            sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault,
            load_config=load_config, state_agreement=state_agreement)
    if sys.argv[1:2] == ["changes"]:
        return load_source("wiki_cli_changes", str(Path(__file__).with_name("wiki_changes.py"))).main(
            sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault,
            load_config=load_config, state_agreement=state_agreement)
    if sys.argv[1:2] == ["source-review"]:
        return load_source("wiki_cli_source_review", str(Path(__file__).with_name("source_review.py"))).main(
            sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault,
            load_config=load_config, state_agreement=state_agreement)
    if sys.argv[1:2] == ["export"]:
        return load_source("wiki_cli_export", str(Path(__file__).with_name("wiki_export.py"))).main(
            sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault, load_config=load_config)
    if sys.argv[1:2] == ["evidence"]:
        try:
            module = load_source("wiki_cli_evidence", str(Path(__file__).with_name("wiki_evidence.py")))
        except ModuleNotFoundError as exc:
            if exc.name not in {"markdown_it", "mdurl"}:
                raise
            message = "evidence requires markdown-it-py; install the package requirements.txt"
            if "--json" in sys.argv[2:]:
                print(json.dumps({"code": "dependency-missing", "error": message}, ensure_ascii=False))
            else:
                print(f"obsidian-second-brain: {message}", file=sys.stderr)
            return 1
        return module.main(sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault, load_config=load_config)
    if sys.argv[1:2] == ["maintenance"]:
        try:
            module = load_source("wiki_cli_maintenance", str(Path(__file__).with_name("maintenance.py")))
        except ModuleNotFoundError as exc:
            if exc.name not in {"markdown_it", "mdurl"}:
                raise
            message = ("maintenance requires markdown-it-py; install it with "
                       "python3 -m pip install 'markdown-it-py>=4.2.0,<5' "
                       "or install the package's requirements.txt")
            if "--json" in sys.argv[2:]:
                print(json.dumps({"code": "dependency-missing", "error": message}, ensure_ascii=False))
            else:
                print(f"obsidian-second-brain: {message}", file=sys.stderr)
            return 1
        return module.main(sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault, load_config=load_config)
    if sys.argv[1:2] == ["okf-upgrade"]:
        # `okf-upgrade` (CLI only: no MCP or Pi tool) has its own options and mutually exclusive modes.
        return load_source("wiki_cli_okf_upgrade", str(Path(__file__).with_name("okf_upgrade.py"))).main(
            sys.argv[2:], config_path=config_path, resolve_vault=resolve_vault, load_config=load_config)
    parser = CliParser(description=__doc__, epilog=COMMANDS_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("connect", "index-adopt", "setup", "doctor", "search", "read", "outline", "catalog", "build", "evidence-report", "batch-inspect", "batch-apply", "batch-recover", "batch-rollback", "capture-inspect", "capture-apply", "observe-inspect", "observe-apply", "baseline-inspect", "baseline-apply", "source-history", "source-check", "source-record"))
    parser.add_argument("query", nargs="?", help="search terms (required for search)")
    parser.add_argument("--vault", help="explicit vault root; overrides OBSIDIAN_VAULT_PATH and config")
    parser.add_argument("--config", help="config JSON path (default: OBSIDIAN_AGENT_CONFIG or standard user config)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--limit", type=int, default=10, help="maximum search results (0–100; a larger value returns 100) or outline entries (outline: 1–100)")
    parser.add_argument("--offset", type=int, default=0, help="outline or catalog entry offset")
    parser.add_argument("--prefix", help="catalog: exact wiki-relative directory prefix (default: wiki)")
    parser.add_argument("--expected-snapshot", help="catalog: snapshot token for a paginated continuation")
    parser.add_argument("--start", type=int, help="read range start character offset (zero-based)")
    parser.add_argument("--end", type=int, help="read range end character offset (zero-based, exclusive)")
    parser.add_argument("--section", help="read an outline section ID")
    parser.add_argument("--expected-hash", help="raw source SHA-256 from outline or search readRef")
    parser.add_argument("--view", choices=("raw", "current"), default="raw", help="read raw or current-projected content")
    parser.add_argument("--max-chars", type=int, default=READS_MODULE.MAX_CHARS_DEFAULT, help="read budget (1–12000 decoded characters)")
    parser.add_argument("--cursor", type=int, help="absolute continuation cursor within the original selection")
    for field in ("type", "path", "status", "project", "date-from", "date-to"):
        parser.add_argument("--filter-" + field, action="append", help=f"search: exact {field} filter (date bounds are inclusive last_updated)")
    parser.add_argument("--answer-window", action="store_true", help="search: prefer a context window in semantic excerpts; does not enable hybrid retrieval")
    parser.add_argument("--hybrid", action="store_true", default=None, help="force cached semantic chunk + BM25 rank fusion (default: on when features.semantic.enabled and the cached model verifies)")
    parser.add_argument("--no-hybrid", dest="hybrid", action="store_false", default=None, help="force BM25 only, even with features.semantic.enabled")
    parser.add_argument("--semantic-chunks", action="store_true", help="manual input-incremental semantic document build; never installs a model; requires build")
    parser.add_argument("--ollama-url", help="loopback Ollama URL (semantic operations only; default: features.semantic.ollamaUrl, http://127.0.0.1:11434)")
    parser.add_argument("--ollama-model", help=f"already-installed embedding model; no download is attempted (default: features.semantic.model, {SEMANTIC_DEFAULTS['model']})")
    parser.add_argument("--prompt-profile", choices=semantic_profiles.PROFILE_NAMES, help="embedding prompt profile (default: features.semantic.promptProfile, auto)")
    parser.add_argument("--timeout", type=float, help="query embedding and model-identity timeout in seconds (default: features.semantic.queryTimeout, 8)")
    parser.add_argument("--batch-size", type=int, help="build --semantic-chunks: maximum inputs per /api/embed request (default: features.semantic.batchSize, 16)")
    parser.add_argument("--batch-timeout", type=float, help="build --semantic-chunks: timeout in seconds for each embedding batch request (default: features.semantic.batchTimeout, 60)")
    parser.add_argument("--probe-semantic", action="store_true", help="doctor: opt in to one loopback embedding request that reports whether --ollama-model loads (uses --ollama-url and --timeout)")
    parser.add_argument("--probe-filesystem", metavar="DIR", help="doctor: opt in to a filesystem capability probe (locks, hard links, dir_fd, replace) of DIR; writes only a temporary subdirectory of DIR and removes it")
    parser.add_argument("--as-of", help="fixed ISO date or offset timestamp for repeatable evidence-report freshness evaluation")
    parser.add_argument("--bundle", help="versioned batch operation JSON file")
    parser.add_argument("--plan-hash", help="exact reviewed plan hash from batch-inspect")
    parser.add_argument("--batch-id", help="batch identifier for recovery/rollback")
    parser.add_argument("--authority", choices=("wiki-page", "source-capture", "wiki-ledger"), default="wiki-page")
    parser.add_argument("--source", action="append", default=[], help="explicit absolute local text source; repeat to select multiple")
    parser.add_argument("--page", action="append", default=[], help="existing wiki page to link; repeat as wiki-relative path")
    parser.add_argument("--adapter", choices=("eml", "chat", "structured"), help="capture: convert every --source to plain text before capture")
    parser.add_argument("--field", action="append", default=[], help="capture --adapter structured: field to keep; repeat to select multiple")
    parser.add_argument("--show-text", action="store_true", help="capture-inspect --adapter: include the exact text that would be stored")
    parser.add_argument("--selection", help="strict version-1 source observation or reconciliation selection JSON")
    parser.add_argument("--source-root", help="invocation-only absolute mapping for selected local source root")
    parser.add_argument("--locator", help="source-record: exact portable locator to store (for example local:<root-id>/<percent-encoded path> or an https URL)")
    parser.add_argument("--content-hash", help="source-record: sha256:<hex> of the source bytes, instead of --source")
    parser.add_argument("--root-id", help="portable root identifier for source-check")
    parser.add_argument("--observation-id", help="selected observation ID for source-history")
    parser.add_argument("--allow-move", action="store_true", help="explicitly approve review of a selected asset locator move")
    parser.add_argument("--configure", action="store_true", help="setup: review the integration config and Obsidian Git settings phase")
    parser.add_argument("--apply", action="store_true", help="setup: apply the plan confirmed by --confirm")
    parser.add_argument("--confirm", help="setup: exact plan hash shown by the reviewed preview")
    parser.add_argument("--moved-from", help="setup --sync-owner obsidian-git: the previous path of a moved vault")
    parser.add_argument("--replace-ownership-record", action="store_true",
                        help="setup --sync-owner obsidian-git: replace the vault's differing ownership record (backed up)")
    parser.add_argument("--sync-owner", choices=SYNC_OWNERS, help="setup: who syncs the vault. external or none keep all package state outside the vault (apply probes its filesystem first); required when --configure creates a new config, otherwise an existing config keeps its value")
    parser.add_argument("--python", help=f"setup --configure: the Python {MIN_PYTHON_TEXT}+ with PyYAML to save as the config's `python` (default: the saved one, else the one running setup)")
    parser.add_argument("--quick", action="store_true", help="doctor: check freshness by file fingerprint and skip the checks that read every page (depth.skipped names them)")
    parser.add_argument("--skip-okf-upgrade", action="store_true", help="doctor: skip the OKF 0.3 readiness scan (okfUpgrade.skipped is true)")
    args = parser.parse_args()
    # Parse again with option defaults suppressed: what is left was typed, even if it repeats a default or is false.
    for action in parser._actions:
        if action.option_strings:
            action.default = argparse.SUPPRESS
    supplied = set(vars(parser.parse_args())) - {"command", "query"}
    if (args.prefix is not None or args.expected_snapshot is not None) and args.command != "catalog":
        parser.error("--prefix and --expected-snapshot require catalog")
    if args.answer_window and args.command != "search":
        parser.error("--answer-window requires search")
    if args.probe_semantic and args.command != "doctor":
        parser.error("--probe-semantic requires doctor")
    if args.probe_filesystem is not None and args.command != "doctor":
        parser.error("--probe-filesystem requires doctor")
    if (args.batch_size is not None or args.batch_timeout is not None) and not args.semantic_chunks:
        parser.error("--batch-size and --batch-timeout require build --semantic-chunks")
    if (args.adapter or args.field) and args.command not in {"capture-inspect", "capture-apply"}:
        parser.error("--adapter and --field require capture-inspect or capture-apply")
    if args.show_text and (args.command != "capture-inspect" or not args.adapter):
        parser.error("--show-text requires capture-inspect with --adapter")
    if args.command == "connect":
        parser.error("connect must be the first argument: obsidian-second-brain connect [agent...] [--apply --confirm <planHash>]")
    if args.command == "index-adopt":
        parser.error("index-adopt must be the first argument: obsidian-second-brain index-adopt <path> [--apply --confirm <planHash>]")

    def fail(message: str, code: str = "command-error") -> int:
        if args.json:
            print(json.dumps({"code": code, "error": message}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"obsidian-second-brain: {message}", file=sys.stderr)
        return 1

    filter_fields = ("type", "path", "status", "project", "date_from", "date_to")
    filter_values = {field: getattr(args, "filter_" + field) for field in filter_fields
                     if getattr(args, "filter_" + field) is not None}
    if filter_values and args.command != "search":
        parser.error("--filter-* options require search")
    if any(len(values) != 1 for values in filter_values.values()):
        return fail("each search filter may be specified only once", "invalid-filter")
    search_filters = {field: values[0] for field, values in filter_values.items()}
    try:
        retrieval_filters.validate(search_filters)
    except ValueError as exc:
        return fail(str(exc), "invalid-filter")

    # What each command reads besides --json. Every other typed option is refused before any config, vault or state access.
    located = {"vault", "config"}
    # doctor and build read the embedding settings only in the mode that embeds.
    embedding = {"ollama_url", "ollama_model", "timeout"}
    accepted = {
        "setup": {"vault", "configure", "apply", "confirm", "sync_owner", "python", "moved_from",
                  "replace_ownership_record"},
        "doctor": located | {"quick", "skip_okf_upgrade", "probe_semantic", "probe_filesystem"} | (embedding if args.probe_semantic else set()),
        "search": located | embedding | {"limit", "hybrid", "prompt_profile", "answer_window"} | {"filter_" + field for field in filter_fields},
        "read": {"vault", "page", "expected_hash", "section", "start", "end", "view", "max_chars", "cursor"},
        "outline": {"vault", "page", "expected_hash", "limit", "offset"},
        "catalog": {"vault", "prefix", "limit", "offset", "expected_snapshot"},
        "build": located | {"semantic_chunks"} | (embedding | {"prompt_profile", "batch_size", "batch_timeout"} if args.semantic_chunks else set()),
        "evidence-report": located | {"as_of"},
        "batch-inspect": located | {"bundle", "authority"},
        "batch-apply": located | {"bundle", "authority", "plan_hash"},
        "batch-recover": located | {"batch_id"},
        "batch-rollback": located | {"batch_id"},
        "capture-inspect": located | {"source", "page", "adapter", "field", "show_text"},
        "capture-apply": located | {"source", "page", "adapter", "field", "plan_hash"},
        "observe-inspect": located | {"selection", "source_root", "allow_move"},
        "observe-apply": located | {"selection", "source_root", "allow_move", "plan_hash"},
        "baseline-inspect": located | {"selection"},
        "baseline-apply": located | {"selection", "plan_hash"},
        "source-history": located | {"observation_id", "source_root"},
        "source-check": located | {"root_id", "source_root"},
        "source-record": {"locator", "source", "content_hash"},
    }
    unsupported = sorted(supplied - accepted[args.command] - {"json"})
    unsupported_message = f"unsupported option for {args.command}: " + ", ".join("--" + dest.replace("_", "-") for dest in unsupported)
    # A selected profile that cannot be used refuses every command; doctor reports it and setup may create it.
    if args.command not in {"setup", "doctor"} and profile_name():
        default_config_path(args.config)
    if args.command == "setup":
        # Config selection mirrors bootstrap-vault.py exactly; no other selector applies.
        if args.config is not None:
            parser.error("setup does not accept --config; select the config with --profile or OBSIDIAN_AGENT_CONFIG")
        if args.query is not None:
            parser.error("setup does not accept query terms")
        if unsupported:
            parser.error(unsupported_message)
        if not args.vault:
            parser.error("setup requires --vault")
        if args.confirm is not None and not args.apply:
            parser.error("--confirm requires --apply")
        try:
            output = setup(args.vault, args.configure, args.apply, args.confirm, args.sync_owner, args.python,
                           args.moved_from, args.replace_ownership_record)
        except SetupError as exc:
            return fail(str(exc), exc.code)
        if args.json:
            print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        else:
            print_setup(output)
        return 0
    if (args.configure or args.apply or args.confirm is not None or args.sync_owner is not None or args.python is not None
            or args.moved_from is not None or args.replace_ownership_record):
        parser.error("--configure, --apply, --confirm, --sync-owner, --moved-from, --replace-ownership-record, "
                     "and --python require setup")
    if args.command == "catalog":
        try:
            if unsupported or args.query is not None or not args.vault:
                raise ValueError("catalog requires --vault and accepts only catalog options")
            module = load_source("wiki_cli_catalog", str(Path(__file__).with_name("wiki_catalog.py")))
            result = module.catalog(Path(args.vault).expanduser(), prefix=args.prefix if args.prefix is not None else "wiki", limit=args.limit,
                                    offset=args.offset, expected_snapshot=args.expected_snapshot, visible_only=True)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except (OSError, UnicodeError, ValueError) as exc:
            code = {"CatalogChanged": "catalog-changed", "CatalogLimit": "catalog-limit"}.get(type(exc).__name__, "invalid-catalog")
            payload = {"error": str(exc), "code": code}
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True) if args.json else f"obsidian-second-brain: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
    if args.command in {"read", "outline"}:
        try:
            if args.config is not None:
                raise ValueError("read and outline do not load or accept --config")
            if not args.vault:
                raise ValueError(f"{args.command} requires --vault")
            if args.page is None or len(args.page) != 1:
                raise ValueError(f"{args.command} requires exactly one --page")
            if args.query is not None:
                raise ValueError(f"{args.command} does not accept query terms")
            if args.command == "outline" and supplied & {"section", "start", "end", "cursor"}:
                raise ValueError("outline does not accept read selectors or cursor")
            if args.command == "read" and supplied & {"offset", "limit"}:
                raise ValueError("read does not accept --offset or --limit")
            if unsupported:
                raise ValueError(unsupported_message)
            reads = load_source("wiki_cli_retrieval_reads", str(Path(__file__).with_name("retrieval_reads.py")))
            vault_root = Path(args.vault).expanduser()
            if args.command == "outline":
                if args.offset and not args.expected_hash:
                    raise ValueError("paginated outline continuation requires --expected-hash")
                result = reads.outline_page(vault_root, args.page[0], expected_hash=args.expected_hash,
                                            limit=args.limit, offset=args.offset)
            else:
                result = reads.read_page(vault_root, args.page[0], args.expected_hash or "",
                                         section=args.section, start=args.start, end=args.end,
                                         view=args.view, max_chars=args.max_chars, cursor=args.cursor)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except ModuleNotFoundError as exc:
            if exc.name in {"markdown_it", "mdurl"}:
                message = "read/outline requires markdown-it-py; install requirements.txt"
            else:
                message = str(exc)
            print(json.dumps({"error": message, "code": "dependency-missing"}) if args.json else f"obsidian-second-brain: {message}", file=sys.stderr if not args.json else sys.stdout)
            return 1
        except (OSError, UnicodeError, ValueError) as exc:
            payload = {"error": str(exc), "code": {"SourceChanged": "source-changed", "PageWithdrawn": "page-withdrawn"}.get(type(exc).__name__, "invalid-read")}
            print(json.dumps(payload, ensure_ascii=False, sort_keys=True) if args.json else f"obsidian-second-brain: {exc}", file=sys.stderr if not args.json else sys.stdout)
            return 1
    if args.command == "source-record":
        # Read-only: prints a canonical source record; touches no vault, config or lifecycle state.
        try:
            if args.query is not None:
                raise ValueError("source-record does not accept query terms")
            if unsupported:
                raise ValueError(unsupported_message)
            if args.locator is None:
                raise ValueError("source-record requires --locator")
            if len(args.source) + (args.content_hash is not None) != 1:
                raise ValueError("source-record requires exactly one of --source <file> or --content-hash sha256:<hex>")
            ledger = load_source("wiki_cli_evidence_ledger", str(Path(__file__).with_name("evidence_ledger.py")))
            content_hash = args.content_hash
            if content_hash is None:
                descriptor = os.open(args.source[0], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    os.close(descriptor)
                    raise ValueError("--source must be a regular file")
                with os.fdopen(descriptor, "rb") as stream:
                    digest = hashlib.sha256()
                    while block := stream.read(1024 * 1024):
                        digest.update(block)
                content_hash = "sha256:" + digest.hexdigest()
            print(json.dumps(ledger.make_source_digest(args.locator, content_hash), ensure_ascii=False, sort_keys=True, indent=2))
            return 0
        except (OSError, ValueError) as exc:
            return fail(str(exc), "invalid-arguments")
    if args.command == "source-check":
        if args.query is not None:
            return fail("source-check does not accept query terms", "source-check-error")
        if unsupported:
            return fail("source-check received an unsupported selector", "source-check-error")
        drift = None
        try:
            config_file = config_path(args.config)
            config, error = load_config(config_file)
            if error:
                return fail("invalid selected integration config", "invalid-config")
            vault = resolve_vault(args.vault, config)
            drift = load_source("wiki_cli_source_drift", str(Path(__file__).with_name("source_drift.py")))
            if not args.root_id:
                raise drift.DriftInputError("source-check requires --root-id")
            if not args.source_root:
                raise drift.DriftInputError("source-check requires --source-root")
            if vault is None:
                raise drift.DriftInputError("no vault selected")
            output = drift.check(vault, args.root_id, Path(args.source_root))
            if args.json:
                print(json.dumps(output, ensure_ascii=False, sort_keys=True))
            else:
                print(f"Source check ({output['rootId']}): {'complete' if output['complete'] else 'incomplete'}; snapshot {output['snapshotValidity']}")
                print(f"Coverage: {output['coverage']['selectedAssets']} selected assets; {output['coverage']['discoveredPages']} pages; {len(output['coverage']['unlinkedClaims'])} unlinked claims")
                for item in output["assets"]:
                    reason = item.get("reason", "")
                    print(f"{item['id']}\t{item['state']}\t{reason}\t{item.get('locator', '')}")
                for page in output["pages"]:
                    reasons = ",".join(page.get("reviewReasons", []))
                    print(f"{page['path']}\t{page['state']}\t{reasons}")
                for claim in output["claims"]:
                    if claim["reviewRequired"]:
                        print(f"{claim['id']}\treview-suggested\t{','.join(claim['reviewReasons'])}")
                for issue in output["issues"]:
                    detail = ",".join(value for value in (issue.get("path"), issue.get("id"), issue.get("reason"), issue.get("cause")) if value)
                    print(f"Check issue: {issue.get('state', 'unavailable')}\t{detail}")
            return 0 if output["complete"] else 1
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            if drift is not None and isinstance(exc, drift.DriftInputError):
                message = str(exc)
            else:
                cause = drift._reason(exc) if drift is not None else "inspection-failed"
                message = "source check could not safely complete"
                if cause != "inspection-failed":
                    message += f" ({cause})"
            return fail(message, "source-check-error")
    if args.command == "search" and not args.query:
        parser.error("search requires query terms")
    if args.command == "search" and args.limit < 0:
        parser.error("search --limit must not be negative")
    if args.command != "search" and args.query is not None:
        parser.error(f"{args.command} does not accept query terms")
    if args.semantic_chunks and args.command != "build":
        parser.error("--semantic-chunks requires build")
    if args.hybrid is not None and args.command != "search":
        parser.error("--hybrid and --no-hybrid require search")
    if args.quick and args.command != "doctor":
        parser.error("--quick requires doctor")
    if args.skip_okf_upgrade and args.command != "doctor":
        parser.error("--skip-okf-upgrade requires doctor")
    if args.as_of is not None and args.command != "evidence-report":
        parser.error("--as-of requires evidence-report")
    if unsupported:
        if args.command in {"doctor", "build"} and embedding & set(unsupported):
            unsupported_message += " (embedding options require doctor --probe-semantic or build --semantic-chunks)"
        parser.error(unsupported_message)
    profile_error = None
    try:
        config_file = config_path(args.config)
    except ProfileError as exc:  # doctor reports it and diagnoses nothing else; every other command refused above
        if args.command != "doctor":
            raise
        name = os.environ.get(PROFILE_ENV, "")
        config_file = (profile_config_path(name) if name and exc.code != "profile-conflict" and PROFILE_NAME.fullmatch(name)
                       else Path(args.config or os.environ.get("OBSIDIAN_AGENT_CONFIG") or profile_config_path(DEFAULT_PROFILE)).expanduser().absolute())
        profile_error = str(exc)
    config, error = (None, profile_error) if profile_error else load_config(config_file)
    write_commands = {"batch-inspect", "batch-apply", "batch-recover", "batch-rollback",
                      "capture-inspect", "capture-apply", "observe-inspect", "observe-apply",
                      "baseline-inspect", "baseline-apply"}
    if args.command in write_commands and error:
        return fail(f"invalid selected integration config: {error}")
    # A refused selection never falls back to another vault, not even the one OBSIDIAN_VAULT_PATH names.
    vault = None if profile_error and not args.vault else resolve_vault(args.vault, config)
    if vault is not None and (args.command in write_commands or args.command == "build"):
        # Every command that writes package state refuses before its first write when sync.owner and the vault's
        # state layout disagree (a missing external layout would otherwise fall back to .vault-meta in the vault).
        if disagreement := state_agreement(config, vault):
            return fail(disagreement, disagreement.partition(":")[0])
    if args.command in {"observe-inspect", "observe-apply", "baseline-inspect", "baseline-apply", "source-history"}:
        try:
            source_module = load_source("wiki_cli_source_baselines", str(Path(__file__).with_name("source_baselines.py")))
            batch_module = load_source("source_baselines_batch", str(Path(__file__).with_name("wiki_batch.py")))
            if vault is None:
                raise source_module.SourceBaselineError("no vault selected")
            if args.command in {"observe-inspect", "observe-apply", "source-history"} and not args.source_root:
                raise source_module.SourceBaselineError("--source-root requires an explicit absolute mapped root")
            if args.command == "source-history":
                if not args.observation_id:
                    raise source_module.SourceBaselineError("source-history requires --observation-id")
                records = source_module._ledger_records(vault)
                pair = records.get(args.observation_id)
                if pair is None or pair[0].get("kind") != "observation":
                    raise source_module.SourceBaselineError("selected observation is unavailable")
                context = pair[0].get("gitContext", {})
                result = source_module.history_availability(Path(args.source_root), context.get("head"))
                result["observationId"] = args.observation_id
            else:
                if not args.selection:
                    raise source_module.SourceBaselineError(f"{args.command} requires --selection")
                selection = json.loads(Path(args.selection).read_text(encoding="utf-8"))
                baseline_command = args.command.startswith("baseline-")
                bundle = (source_module.baseline_bundle(vault, selection) if baseline_command else
                          source_module.observation_bundle(vault, Path(args.source_root), selection, allow_move=args.allow_move))
                inspect_command = args.command.endswith("inspect")
                binding = {"command": "baseline" if baseline_command else "observe",
                           "vault": str(Path(vault).resolve(strict=True)),
                           "config": batch_module.config_identity(config_file), "selection": selection}
                if not baseline_command:
                    binding["sourceRootHash"] = batch_module.sha(
                        str(Path(args.source_root).expanduser().absolute()).encode("utf-8"))
                if not bundle["operations"]:
                    current_records = source_module._ledger_records(vault)
                    noop_material = {**binding, "records": {
                        key: batch_module.sha(raw) for key, (_record, raw) in sorted(current_records.items())},
                        "noop": True}
                    outer_hash = batch_module.sha(batch_module.canonical_json(noop_material))
                    if inspect_command:
                        result = {"planHash": outer_hash, "authority": "wiki-ledger", "targets": [], "noop": True}
                    else:
                        replay = batch_module.completed_cli_replay(vault, args.plan_hash or "", binding, config_file)
                        if replay is not None:
                            result = replay
                        elif args.plan_hash != outer_hash:
                            raise source_module.SourceBaselineError("approval hash does not bind current no-op selection, config, and records")
                        else:
                            result = {"planHash": outer_hash, "phase": "complete", "noop": True}
                else:
                    reviewed = batch_module.inspect(vault, bundle, config_file, "wiki-ledger")
                    approval_binding = {**binding, "ledgerPlanHash": reviewed["planHash"]}
                    outer_hash = batch_module.sha(batch_module.canonical_json(approval_binding))
                    if inspect_command:
                        result = {**reviewed, "planHash": outer_hash}
                    else:
                        if args.plan_hash != outer_hash:
                            raise source_module.SourceBaselineError("approval hash does not bind current selection, root mapping, config, or ledger plan")
                        result = batch_module.apply(vault, bundle, config_file, reviewed["planHash"], "wiki-ledger",
                                                    cli_binding=approval_binding, cli_plan_hash=outer_hash)
                        # Name the hash the user approved, not the inner ledger plan it binds.
                        result = {**result, "planHash": outer_hash}
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError,
                source_module.SourceBaselineError, batch_module.BatchError) as exc:
            return fail(str(exc))
    if args.command == "evidence-report":
        try:
            if vault is None:
                raise ValueError("no vault selected")
            reports = load_source("wiki_cli_evidence_reports", str(Path(__file__).with_name("evidence_reports.py")))
            result = reports.build_report(vault, args.as_of)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except ModuleNotFoundError as exc:
            if exc.name in {"markdown_it", "mdurl"}:
                message = ("evidence-report requires markdown-it-py; install it with "
                           "python3 -m pip install 'markdown-it-py>=4.2.0,<5' "
                           "or install the package's requirements.txt")
                return fail(message, "dependency-missing")
            return fail(str(exc), "dependency-missing")
        except (OSError, UnicodeError, ValueError) as exc:
            return fail(str(exc))
    if args.command in {"capture-inspect", "capture-apply"}:
        try:
            capture_module = load_source("wiki_cli_capture", str(Path(__file__).with_name("local_capture.py")))
            if not args.source:
                parser.error(f"{args.command} requires at least one --source")
            if vault is None:
                raise capture_module.CaptureError("no vault selected")
            selected = [Path(item) for item in args.source]
            adapting = {"adapter": args.adapter, "fields": tuple(args.field)}
            result = (capture_module.inspect(vault, selected, config_file, args.page, **adapting, show_text=args.show_text)
                      if args.command == "capture-inspect" else
                      capture_module.apply(vault, selected, config_file, args.plan_hash or "", args.page, **adapting))
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except ModuleNotFoundError as exc:
            return fail(str(exc), "dependency-missing")
        except (OSError, ValueError, capture_module.CaptureError, capture_module.BATCH.BatchError) as exc:
            return fail(str(exc))
    batch_commands = {"batch-inspect", "batch-apply", "batch-recover", "batch-rollback"}
    if args.command in batch_commands:
        try:
            batch_module = load_source("wiki_cli_batch", str(Path(__file__).with_name("wiki_batch.py")))
            if args.command in {"batch-inspect", "batch-apply"}:
                if not args.bundle:
                    parser.error(f"{args.command} requires --bundle")
                if vault is None:
                    raise batch_module.BatchError("no vault selected")
                bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
                result = (batch_module.inspect(vault, bundle, config_file, args.authority) if args.command == "batch-inspect"
                          else batch_module.apply(vault, bundle, config_file, args.plan_hash or "", args.authority))
            else:
                if not args.batch_id:
                    parser.error(f"{args.command} requires --batch-id")
                if vault is None:
                    raise batch_module.BatchError("no vault selected")
                result = (batch_module.recover(vault, args.batch_id, config_file) if args.command == "batch-recover"
                          else batch_module.rollback(vault, args.batch_id, config_file))
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except ModuleNotFoundError as exc:
            return fail(str(exc), "dependency-missing")
        except (OSError, ValueError, batch_module.BatchError, batch_module.LIFECYCLE.LifecycleError) as exc:
            return fail(str(exc))
    semantic = semantic_profiles.resolve(
        semantic_settings(None if error else config), url=args.ollama_url, model=args.ollama_model, timeout=args.timeout,
        profile=args.prompt_profile, batch_size=args.batch_size, batch_timeout=args.batch_timeout)
    if args.command == "doctor":
        output = doctor(config_file, config, error, vault, okf_upgrade=not args.skip_okf_upgrade, quick=args.quick)
        if args.probe_semantic:
            add_semantic_probe(output, semantic["url"], semantic["model"], semantic["timeout"])
        if args.probe_filesystem is not None:
            add_filesystem_probe(output, args.probe_filesystem)
        status = 0 if output["config"]["valid"] and output["dependencies"]["pythonSupported"] else 1
    elif args.command == "search":
        output = search(vault, args.query, args.limit, args.hybrid, args.ollama_url, args.ollama_model, args.timeout,
                        None if error else config, args.prompt_profile, deadline_alarm=True, answer_window=args.answer_window,
                        filters=search_filters)
        status = 1 if output.get("filterError") else 0
    elif args.command == "build":
        if vault is None:
            output = {"vault": None, "indexed": 0, "semantic": None, "error": "no vault selected"}
            status = 1
        else:
            try:
                retry_token = LIFECYCLE_MODULE.retrieval_status(vault).get("token")
                count = INDEX_MODULE.build(vault)
                if retry_token:
                    LIFECYCLE_MODULE.acknowledge_retrieval(vault, retry_token)
            except (OSError, UnicodeError, ValueError) as exc:
                output = {"vault": str(vault), "indexed": 0, "semantic": None, "error": str(exc)}
                status = 1
            else:
                output = {"vault": str(vault), "indexed": count, "semantic": None}
                status = 0
                if args.semantic_chunks:
                    try:
                        chunk_module = load_source("wiki_cli_semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
                        built = chunk_module.build(vault, semantic["url"], semantic["model"], timeout=semantic["timeout"],
                                                   batch_size=semantic["batchSize"], batch_timeout=semantic["batchTimeout"], prompt=semantic["prompt"])
                        output["semantic"] = {key: built[key] for key in ("indexed", "reused", "deferred", "deferredReasons", "embeddedInputs", "embeddedChars", "reusedInputs", "embedRequests", "migration", "buildSeconds", "cacheBytes")}
                    except Exception as exc:
                        output["semantic"] = {"error": str(exc), "deferred": [], "deferredReasons": {}}
                        output["semanticFallback"] = "page-level BM25 remains available"
    else:
        parser.error(f"unsupported command: {args.command}")
    if args.json:
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    else:
        if args.command == "doctor":
            print(f"Vault: {output['vault'] or 'not selected'}")
            if output["depth"]["level"] == "quick":
                print("Depth: quick; not checked: page content hashes, OKF upgrade readiness, retrieval policies, semantic coverage")
            print(f"Config: {'valid' if output['config']['valid'] else 'invalid'} ({output['config']['path']})")
            if profiles := output.get("profiles"):
                active = profiles["active"]
                print(f"Active profile: {active['name'] or 'none'} (from {active['source']})")
                for entry in profiles["entries"]:
                    print(f"Profile {entry['name']}: {'valid' if entry['valid'] else entry['code']} (vault {entry['vault'] or 'unknown'}; {entry['config']})")
                if profiles.get("error"):
                    print(profiles["error"], file=sys.stderr)
            print(f"Retrieval: {'ready' if output['readiness']['diagnostics']['retrieval']['ready'] else output['readiness']['diagnostics']['retrieval']['reason']}")
            print(f"Lifecycle: {output['readiness']['diagnostics']['lifecycle']['state']}")
            recall = output["autoRecall"]
            # Off by default: the human report is unchanged until recall is enabled or invalid.
            if recall["enabled"] or not recall["valid"]:
                print("Auto recall: " + ("invalid, disabled" if not recall["valid"] else
                                         f"on, {recall['maxResults']} results, {recall['tokenBudget']} tokens" + ("" if recall["ready"] else f" (not ready: {recall['reason']})")))
            if recall["error"]:
                print(recall["error"], file=sys.stderr)
            semantic_state = output["semantic"]
            # Off by default, like auto recall: the human report changes only when semantic search is enabled or invalid.
            if semantic_state["enabled"] or not semantic_state["valid"]:
                print("Semantic search: " + ("invalid, disabled" if not semantic_state["valid"] else
                      f"on, {semantic_state['model']}, profile {semantic_state['resolvedProfile']}, background refresh "
                      + ("on" if semantic_state["refreshActive"] else "off")
                      + ("" if not semantic_state["cache"] or semantic_state["cache"]["matchesConfig"] is not False else "; cache built for another model or profile"
                         + (" (migration pending)" if semantic_state["cache"]["migrationPending"] else "; hybrid can use it while its model verifies (`build --semantic-chunks` to migrate)"))))
            if semantic_state["error"]:
                print(semantic_state["error"], file=sys.stderr)
            pi = output["pi"]
            if pi["toolExposure"] != "direct" or not pi["valid"]:
                print(f"Pi tool exposure: {pi['toolExposure']}")
            if pi["skillExposure"] != "all":
                print(f"Pi skill exposure: {pi['skillExposure']}")
            if pi["error"]:
                print(pi["error"], file=sys.stderr)
            print(f"Cache exclusions: {output['readiness']['diagnostics']['cacheExclusions']['detail']}")
            sync_state = output["sync"]
            # Quiet for the default owner, like the other optional sections: shown for an external or none vault or a layout problem.
            if sync_state["owner"] in EXTERNAL_SYNC_OWNERS or sync_state["stateLayout"]["agreement"]:
                layout_state = sync_state["stateLayout"]
                print(f"Sync owner: {sync_state['owner']}; state layout: {layout_state['kind'] or 'unavailable'}"
                      + (f" ({layout_state['directory']})" if layout_state["directory"] else ""))
                if layout_state["agreement"]:
                    print(f"State layout problem: {layout_state['agreement']}")
            for advisory in sync_state["advisories"]:
                print(f"Advisory {advisory['code']}: {advisory['detail']}")
                for entry in advisory["entries"]:
                    print("  " + (f"{entry['id']}\t{entry['vault']}" if isinstance(entry, dict) else entry))
            readiness = output["readiness"]
            print(f"Stage: {readiness['stage']}" + (f" ({readiness['reason']})" if readiness["reason"] else ""))
            if note := (output["dependencies"].get("savedPython") or {}).get("note"):
                print(f"Note: {note}")
            for name, capability in output["capabilities"].items():
                print(f"Capability {name}: {capability['state']}" + (f" ({capability['reason']})" if capability["reason"] else ""))
                if capability.get("coverage"):
                    coverage = capability["coverage"]
                    print(f"  Semantic coverage: {coverage['indexed']}/{coverage['total']} pages ({coverage['stale']} stale, {coverage['missing']} not indexed)")
                elif "coverage" in capability:
                    print("  Semantic coverage: " + ("not measured by --quick" if output["depth"]["level"] == "quick"
                                                     else "unknown (rebuild with build --semantic-chunks to report it)"))
                if "probe" in capability:
                    probe = capability["probe"]
                    print(f"  Semantic probe: {probe['model']} " + (f"loads (dimension {probe['dimension']})" if probe["loads"] else
                          f"does not load ({probe['code']}" + (f": {probe['error']}" if probe["error"] else "") + ")"))
            if "filesystemProbe" in output:
                fs_report = output["filesystemProbe"]
                if "error" in fs_report:
                    print(f"Filesystem probe: {fs_report['error']}")
                else:
                    failed = [name for name, check in {**fs_report["checks"], "cleanup": fs_report["cleanup"]}.items() if check["ok"] is False]
                    print(f"Filesystem probe: {fs_report['directory']}: " + ("all checks passed" if fs_report["allOk"] else "failed: " + ", ".join(failed)))
            print_next_actions(readiness["nextActions"])
            if line := retrieval_policy_line(output["retrievalPolicy"]):
                print(line)
            if line := okf_upgrade_line(output["okfUpgrade"]):
                print(line)
                print_next_actions(output["okfUpgrade"]["nextActions"])
            for name, agent in output["connect"]["agents"].items():
                # Quiet by default: only wired, stale, manual-only or detected agents are listed.
                if agent["state"] != "absent" or agent["detected"]:
                    print(f"Connect {name}: {agent['state']}" + (f" ({', '.join(reason['code'] for reason in agent['reasons'])})" if agent["reasons"] else ""))
            if output["connect"]["skillsShadowed"]:
                print("Pi loads these copies instead of the package skills: " + ", ".join(item["name"] for item in output["connect"]["skillsShadowed"])
                      + " in ~/.agents/skills (skillsShadowed); remove them before first-time setup in Pi")
            print_next_actions(output["connect"]["nextActions"])
            if output["connect"]["manifest"]["error"]:
                print(output["connect"]["manifest"]["error"], file=sys.stderr)
            if output['config']['error']:
                print(output['config']['error'], file=sys.stderr)
            if output['dependencies']['pythonError']:
                print(output['dependencies']['pythonError'], file=sys.stderr)
        elif args.command == "search":
            for rank, item in enumerate(output["results"], 1):
                print(f"{rank}. {item['path']}:{item['lineStart']}-{item['lineEnd']}\t{item['score']:.6f}\t{item['excerpt']}")
                lifecycle = item.get("lifecycle", {})
                labels = []
                if "status" in lifecycle:
                    labels.append(f"status={json.dumps(lifecycle['status'], ensure_ascii=False)}")
                if "staleAfter" in lifecycle:
                    value = lifecycle["staleAfter"]
                    labels.append(f"stale_after={json.dumps(value['declared'], ensure_ascii=False)} ({value['state']})")
                if "replacement" in lifecycle:
                    value = lifecycle["replacement"]
                    labels.append(f"superseded_by={json.dumps(value['declared'], ensure_ascii=False)} ({value['state']})")
                if labels:
                    print("   Current declarations: " + "; ".join(labels))
            if not output["results"]:
                print(output.get("reason") or "No indexed matches; use wiki/index.md navigation.")
            print(f"Freshness: {output['freshness']}; fallback: {output['fallback']}"
                  + (f" ({output['fallbackReason']})" if output.get("fallbackReason") else ""), file=sys.stderr)
            if output.get("semanticCoverage"):
                print(RETRIEVAL_MODULE.coverage_note(output["semanticCoverage"]), file=sys.stderr)
            elif output.get("semanticCoverageReason"):
                print(f"Semantic {output['semanticCoverageReason']}", file=sys.stderr)
        else:
            print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
