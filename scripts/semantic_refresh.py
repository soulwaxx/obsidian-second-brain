#!/usr/bin/env python3
"""Opt-in background incremental semantic refresh (``features.semantic.refresh``).

``start`` is what hooks and the Pi extension call after a lifecycle finalize and at session start: it
only spawns ``run`` in a new session (stdio detached, no waiting) and returns at once, so it can never
block a turn or a hook. ``run`` is the low-priority worker:

1. Gate: ``features.semantic`` valid, ``enabled`` and ``refresh`` (the config is read through
   ``config_contract.py`` only).
2. It writes only the derived cache under ``.vault-meta/retrieval/`` (the external state directory's ``retrieval/``
   when ``sync.owner`` is ``external`` or ``none``, where no Git gate applies), and only while the existing
   exclusion diagnostic (``wiki_lifecycle.scope_not_ignored``) reports that scope as Git-ignored.
3. One worker per vault: a non-blocking ``flock`` on ``semantic-refresh.lock``; a second worker exits
   ``already-running``.
4. Pages the retrieval policy now excludes are removed from the caches, offline (``purge_excluded``;
   ``purged`` in the result). Then the loopback endpoint and the installed model identity must verify,
   otherwise nothing is built.
5. A cheap check (cache identity header, coverage map) skips the build when the cache is current for the
   configured model and prompt profile; otherwise ``semantic-chunks.py build`` runs. A changed model or
   profile builds ``chunks.next.json`` and switches atomically only when complete, while searches keep
   using the old vectors (see ``semantic-chunks.py``). When the cache is current and a half-finished
   migration cache is left over (the profile went back to the served model), the leftover is deleted.
6. Between embedding requests the worker re-reads the config through ``config_contract.py``; once the
   feature or ``refresh`` is off, the config is invalid, or the model or prompt profile changed, it sends
   no further request and stops cleanly (``stopped``). Progress already published stays in the cache file
   (``chunks.next.json`` during a migration) and a later run resumes from it.

Everything the worker prints goes to ``retrieval/semantic-refresh.log`` in the same state directory (one JSON line
per event; truncated when it exceeds 256 KiB). Nothing here touches pages, navigation, the log or Git.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from config_contract import (ProfileError, default_config_path, load_config, load_state_layout, profile_name,
                             semantic_settings, state_agreement)
from module_loading import load_source
import semantic_profiles

LOCK_NAME = "semantic-refresh.lock"
LOG_NAME = "semantic-refresh.log"
NEXT_NAME = "chunks.next.json"
LOG_LIMIT = 256 * 1024
NICE_INCREMENT = 10


def retrieval_dir(vault: Path) -> Path | None:
    """The existing derived-cache directory, or None when it is missing or reached through a symlink."""
    module = load_state_layout()
    try:
        layout = module.resolve(vault, tolerate_unsafe_root=True) if module is not None else None
    except module.StateLayoutError:
        return None
    chain = layout.chain("retrieval") if layout is not None else (vault / ".vault-meta", vault / ".vault-meta" / "retrieval")
    directory = chain[-1]
    if any(path.is_symlink() for path in chain) or not directory.is_dir():
        return None
    return directory


def build_needed(vault: Path, options: dict[str, Any], chunks, retrieve) -> str | None:
    """Why a build is needed, or None when the cache is current for the configured model and profile.

    Reads a bounded cache prefix and page hashes only; never parses vectors."""
    cache = chunks._INDEX.state_file(vault, chunks.DEFAULT_CACHE)
    if not cache.is_file():
        return "no-cache"
    held = chunks.read_identity(cache)
    if held is None:
        return "no-identity"
    if (held["model"], held["scheme"]) != (options["model"], chunks.input_scheme(options["prompt"])):
        return "model-or-profile-changed"
    coverage = retrieve.semantic_cache_coverage(vault)
    if coverage is None or coverage["indexed"] < coverage["total"]:
        return "pages-not-covered"
    return None


def run(vault: Path, config_path: Path) -> dict[str, Any]:
    """The worker. Returns a status dict (also logged); never raises for an expected refusal."""
    config, error = load_config(config_path)
    settings = semantic_settings(None if error else config)
    if not (settings["valid"] and settings["enabled"] and settings["refresh"]):
        return {"status": "disabled", "reason": settings["error"] or "features.semantic.refresh is off"}
    if disagreement := state_agreement(None if error else config, vault):
        return {"status": disagreement.partition(":")[0], "reason": disagreement}
    lifecycle = load_source("refresh_lifecycle", str(Path(__file__).with_name("wiki_lifecycle.py")))
    if lifecycle.scope_not_ignored(vault, "retrieval"):
        return {"status": "not-ignored", "reason": "the retrieval cache scope is not Git-ignored; nothing is written"}
    directory = retrieval_dir(vault)
    if directory is None:
        return {"status": "no-retrieval-dir", "reason": "no derived retrieval directory yet; nothing is created"}
    lock_path = directory / LOCK_NAME
    if lock_path.is_symlink():
        return {"status": "unsafe", "reason": "the lock path is a symlink"}
    lock = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already-running"}
        try:
            os.nice(NICE_INCREMENT)
        except OSError:
            pass
        options = semantic_profiles.resolve(settings)
        chunks = load_source("refresh_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
        retrieve = load_source("refresh_retrieve", str(Path(__file__).with_name("retrieval.py")))
        # Offline, so an unreachable service cannot keep excluded text in the caches.
        removed = chunks.purge_excluded(vault)
        purged = {"purged": removed} if removed else {}
        try:
            url = chunks.local_endpoint(options["url"])
        except ValueError as exc:
            return {"status": "unavailable", "reason": str(exc), **purged}
        why: dict[str, str] = {}
        if chunks.model_digest(url, options["model"], timeout=options["timeout"], why=why) is None:
            return {"status": "unavailable", "reason": why.get("reason", "model-unverified"), "model": options["model"], **purged}
        # Taken before the decision, so migration progress published meanwhile is not taken for a leftover.
        leftover = chunks.work_identity(vault)
        reason = build_needed(vault, options, chunks, retrieve)
        if reason is None:
            # Current for the configured model and profile: a migration cache left by an earlier change is moot.
            discarded = {"discarded": NEXT_NAME} if chunks.discard_migration(vault, leftover) else {}
            return {"status": "current", **discarded, **purged}

        def should_stop() -> bool:
            now, error = load_config(config_path)
            again = semantic_settings(None if error else now)
            if not (again["valid"] and again["enabled"] and again["refresh"]):
                return True
            changed = semantic_profiles.resolve(again)
            return (changed["model"], changed["prompt"]) != (options["model"], options["prompt"])

        built = chunks.build(vault, url, options["model"], timeout=options["timeout"], batch_size=options["batchSize"],
                             batch_timeout=options["batchTimeout"], prompt=options["prompt"], should_stop=should_stop)
        if built["stopped"]:
            return {"status": "stopped", "because": reason, "reason": "features.semantic changed or refresh was turned off",
                    "migration": built["migration"], "indexed": built["indexed"], "reused": built["reused"],
                    "deferred": len(built["deferred"]), "embedRequests": built["embedRequests"], **purged}
        return {"status": "built", "because": reason, "migration": built["migration"], "indexed": built["indexed"],
                "reused": built["reused"], "deferred": len(built["deferred"]), "embedRequests": built["embedRequests"],
                "seconds": round(built["buildSeconds"], 3), **purged}
    finally:
        os.close(lock)  # releases the flock


def log_path(vault: Path) -> Path | None:
    directory = retrieval_dir(vault)
    return directory / LOG_NAME if directory is not None else None


def append_log(path: Path | None, entry: dict[str, Any]) -> None:
    if path is None or path.is_symlink():
        return
    try:
        mode = "w" if path.exists() and path.stat().st_size > LOG_LIMIT else "a"
        with open(path, mode, encoding="utf-8") as stream:
            stream.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        pass


def worker(vault: Path, config_path: Path) -> int:
    try:
        result = run(vault, config_path)
    except BaseException as exc:  # a detached worker has nobody to report to but its log
        result = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"[:300]}
    # Only a run that did, or tried to do, work is logged: the log lives in the derived scope, and "current",
    # "already-running" and the refusals before the directory checks would only add a line per trigger.
    if result["status"] in {"built", "stopped", "failed", "unavailable"} or result.keys() & {"discarded", "purged"}:
        append_log(log_path(vault), result)
    print(json.dumps(result, sort_keys=True))
    return 0


def start(vault: Path, config_path: Path) -> int:
    """Spawn the worker in its own session and return immediately."""
    try:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run", "--vault", str(vault), "--config", str(config_path)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except OSError as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)[:300]}))
        return 0
    print(json.dumps({"status": "started", "pid": child.pid}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("start", "run"), help="start: spawn the detached worker and return; run: the worker itself")
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True, help="selected integration config")
    args = parser.parse_args()
    try:
        if profile_name() is not None:
            default_config_path(args.config)
    except ProfileError as exc:
        print(f"semantic-refresh: {exc}", file=sys.stderr)
        return 1
    vault = args.vault.expanduser().resolve()
    return start(vault, args.config) if args.command == "start" else worker(vault, args.config)


if __name__ == "__main__":
    raise SystemExit(main())
