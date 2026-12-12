#!/usr/bin/env bash
# LOCAL-ONLY real-vault check (issue #86, D21). Not part of CI, npm scripts or the
# published package: the owner runs it on `main` and on every PR branch, then
# compares the two summaries.
#
#   bash tests/real-vault-check.sh --vault <path> [--summary-out <file>]
#        [--compare <baseline-summary.json>] [--queries-file <file>]
#
# The vault path comes only from --vault or REAL_VAULT_PATH; no personal path is
# stored in the repository. PYTHON selects the interpreter (default python3;
# PyYAML and markdown-it-py are required, see requirements.txt). The hook checks
# also need jq (the hook itself requires it) and are skipped without it.
#
# Guarantees
#  * The real vault is only read. A content snapshot (relative path, kind,
#    sha256, permission mode of every regular file, symlink, directory and
#    special file) is taken before the run, after the read-only phase and at
#    the end. Any difference fails the run and the changed relative paths are
#    listed on stderr only. Excluded from the snapshot: the root `.git/`
#    internals (Git, not the package, owns them) and `.obsidian/workspace*.json`
#    (the Obsidian app rewrites them while it is open). `.vault-meta/` IS
#    snapshotted. Close Obsidian (or pause Obsidian Git) while the check runs,
#    otherwise the app's own writes show up as differences.
#  * `OBSIDIAN_AGENT_CONFIG` points at a temporary properties.json written by
#    this script (vaultPath, plus features.autoRecall.enabled so the recall hook
#    path runs). The owner's ~/.config/obsidian-second-brain/properties.json is
#    never read or written and none of its settings are copied.
#  * Read-only phase commands (vault passed as an argument or via the temporary
#    config): CLI `doctor --json`, CLI `search --json <query>`, CLI `outline`
#    and `read` of the first pages in sorted wiki/**/*.md order, the link lint
#    (`skills/wiki/scripts/okf_mw/lint.py`, read-only by contract), and
#    `hooks/obsidian-session.sh recall` fed a synthetic prompt payload (it only
#    reads the existing BM25 index). `source-check` is skipped: it needs
#    --root-id and --source-root, which are owner data. No command that builds
#    or refreshes the index, syncs, captures or writes is run on the real
#    vault; the snapshots prove it. `doctor` also reads (never writes) the
#    agent-detection locations under $HOME for its `connect` section.
#  * The write phase runs on a clone only: `cp -c -R` (APFS clone, falling back
#    to `cp -R` with a warning) of the whole vault including `.git` and
#    `.vault-meta` into a `mktemp -d` directory, removed by a trap. Terminal
#    batch journals stay bound to the source vault and are moved out of the
#    clone after source doctor confirms there is no unfinished/unreadable work.
#    It runs the
#    hook-guarded write path (prewrite, postwrite, finalize, and a denied write
#    to wiki/index.md), a batch inspect -> apply -> recover of one new page, an
#    index rebuild, then doctor and lint on the clone. This script runs no Git
#    write command (stage, commit, pull, push) anywhere; the package itself
#    only asks Git read-only questions (rev-parse, check-ignore, ls-files).
#  * The JSON summary holds only counts, pass/fail/skip per check, error codes,
#    sha256 digests and timings: never page text, titles or paths. Queries and
#    search result path lists are stored as sha256 so runs can be compared
#    without revealing content. Terminal output (stderr) can contain vault
#    paths, so share only the summary file.
#
# Exit status: 0 all checks passed and the vault is unchanged; 1 a check failed
# or the vault changed; 2 usage or environment error.
set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
usage: bash tests/real-vault-check.sh --vault <path> [--summary-out <file>]
                                      [--compare <baseline-summary.json>]
                                      [--queries-file <file>]
  --vault          vault root (or set REAL_VAULT_PATH); only ever read
  --summary-out    summary JSON (default: ${TMPDIR:-/tmp}/real-vault-check-<time>.json)
  --compare        print per-check differences against an earlier summary
  --queries-file   one search query per line; kept outside the repository
USAGE
  exit 2
}

vault_arg=${REAL_VAULT_PATH:-}
summary_out=
compare=
queries_file=
while [ $# -gt 0 ]; do
  case "$1" in
    --vault) [ $# -ge 2 ] || usage; vault_arg=$2; shift 2 ;;
    --summary-out) [ $# -ge 2 ] || usage; summary_out=$2; shift 2 ;;
    --compare) [ $# -ge 2 ] || usage; compare=$2; shift 2 ;;
    --queries-file) [ $# -ge 2 ] || usage; queries_file=$2; shift 2 ;;
    -h | --help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$vault_arg" ] || { echo "a vault path is required (--vault or REAL_VAULT_PATH)" >&2; usage; }

abs_path() {
  case "$1" in /*) printf '%s\n' "$1" ;; *) printf '%s/%s\n' "$PWD" "$1" ;; esac
}

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
python=${PYTHON:-python3}
command -v "$python" >/dev/null 2>&1 || { echo "Python interpreter not found: $python" >&2; exit 2; }
"$python" -c 'import yaml' 2>/dev/null || { echo "$python needs PyYAML (pip install -r requirements.txt)" >&2; exit 2; }
[ -d "$vault_arg/wiki" ] || { echo "not a vault: wiki/ directory missing" >&2; exit 2; }
vault=$(cd -P -- "$vault_arg" && pwd -P)
[ -z "$compare" ] || compare=$(abs_path "$compare")
[ -z "$queries_file" ] || queries_file=$(abs_path "$queries_file")
tmp_root=${TMPDIR:-/tmp}
if [ -z "$summary_out" ]; then
  summary_out="${tmp_root%/}/real-vault-check-$(date -u +%Y%m%dT%H%M%SZ)-$$.json"
fi
summary_out=$(abs_path "$summary_out")

work=$(mktemp -d "${tmp_root%/}/real-vault-check.XXXXXX")
work=$(cd -P -- "$work" && pwd -P)
cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [ -n "${work:-}" ] && [ -d "$work" ]; then
    # The clone is the only tree below $work that can be read-only (Git objects).
    chmod -R u+w -- "$work" 2>/dev/null || true
    rm -rf -- "$work"
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$work/cwd"
clone=$(mktemp -d "$work/clone.XXXXXX")

helper="$work/real_vault_check.py"
cat >"$helper" <<'PY'
"""Orchestrates tests/real-vault-check.sh; JSON stays in Python (no jq)."""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

SCHEMA = 1
READ_TIMEOUT = 120
BUILD_TIMEOUT = 600
SAMPLE_PAGES = 3
MAX_QUERIES = 5
MAX_QUERY_CHARS = 200
RESERVED = {"index.md", "log.md"}
SAFE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
HEX64 = re.compile(r"[0-9a-f]{64}")
SESSION = "rvc-check-session"


def sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape") if isinstance(text, str) else text).hexdigest()


def safe_code(value) -> str | None:
    """Short enum-like token only; anything else could carry content."""
    if value is None:
        return None
    return value if isinstance(value, str) and SAFE.fullmatch(value) else "other"


def parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


# ---------------------------------------------------------------- snapshot
def file_digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def snapshot(root: str) -> dict[str, tuple[str, str, int]]:
    """Relative path -> (kind, sha256, mode) for everything but the documented exclusions."""
    entries: dict[str, tuple[str, str, int]] = {}
    pending = [""]
    while pending:
        rel = pending.pop()
        with os.scandir(os.path.join(root, rel) if rel else root) as listing:
            children = sorted(listing, key=lambda item: item.name)
        for child in children:
            if not rel and child.name == ".git":
                continue
            if rel == ".obsidian" and fnmatch.fnmatchcase(child.name, "workspace*.json"):
                continue
            path = f"{rel}/{child.name}" if rel else child.name
            info = child.stat(follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                entries[path] = ("symlink", sha(os.readlink(child.path)), mode)
            elif stat.S_ISDIR(info.st_mode):
                entries[path] = ("dir", "", mode)
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                entries[path] = ("file", file_digest(child.path), mode)
            else:
                entries[path] = ("special", "", mode)
    return entries


def tree_digest(entries: dict[str, tuple[str, str, int]]) -> str:
    digest = hashlib.sha256()
    for path in sorted(entries):
        kind, content, mode = entries[path]
        digest.update(f"{kind}\0{mode:o}\0{content}\0{path}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def diff_snapshots(before, after) -> tuple[list[str], dict[str, int]]:
    lines = []
    counts = {"added": 0, "removed": 0, "modified": 0}
    for path in sorted(set(before) | set(after)):
        if path not in before:
            kind = "added"
        elif path not in after:
            kind = "removed"
        elif before[path] != after[path]:
            kind = "modified"
        else:
            continue
        counts[kind] += 1
        lines.append(f"{kind}: {path}")
    return lines, counts


# ------------------------------------------------------------------ runner
class Result:
    def __init__(self, code, out, err, seconds, timed_out=False):
        self.code, self.out, self.err, self.seconds, self.timed_out = code, out, err, seconds, timed_out


class Check:
    def __init__(self, args):
        self.args = args
        self.repo = Path(args.repo)
        self.vault = args.vault
        self.clone = args.clone
        self.work = Path(args.work)
        self.python = args.python
        self.node = shutil.which("node")
        self.jq = shutil.which("jq")
        self.checks: list[dict] = []
        self.started = time.monotonic()
        self.today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        cli_py = str(self.repo / "scripts" / "obsidian-second-brain.py")
        cli_mjs = str(self.repo / "scripts" / "obsidian-second-brain.mjs")
        self.cli = [self.node, cli_mjs] if self.node else [self.python, "-B", cli_py]
        self.hook = ["bash", str(self.repo / "hooks" / "obsidian-session.sh")]
        self.lint = [self.python, "-B", str(self.repo / "skills" / "wiki" / "scripts" / "okf_mw" / "lint.py")]
        self.shim = None
        if self.python != "python3":
            # The hook runs a bare `python3`: make it the selected interpreter.
            self.shim = self.work / "bin"
            self.shim.mkdir()
            shim = self.shim / "python3"
            shim.write_text(f'#!/bin/sh\nexec "{self.python}" "$@"\n')
            shim.chmod(0o755)

    # -- environment: one temporary integration config per tree
    def make_config(self, name: str, vault: str) -> str:
        directory = self.work / name
        directory.mkdir()
        config = directory / "properties.json"
        config.write_text(json.dumps({"vaultPath": vault, "features": {"autoRecall": {"enabled": True}}}))
        return str(config)

    def env(self, config: str) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items()
               if key not in {"OBSIDIAN_VAULT_PATH", "WIKI_MIDDLEWARE_DIR", "OBSIDIAN_AGENT_CONFIG"}}
        env.update(OBSIDIAN_AGENT_CONFIG=config, PYTHONDONTWRITEBYTECODE="1", PYTHON=self.python)
        if self.shim:
            env["PATH"] = f"{self.shim}{os.pathsep}{env.get('PATH', '')}"
        return env

    def run(self, argv, env, *, stdin=None, timeout=READ_TIMEOUT) -> Result:
        start = time.monotonic()
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                    cwd=self.work / "cwd", start_new_session=True)
        except OSError as exc:
            return Result(127, "", str(exc), 0.0)
        timed_out = False
        try:
            out, err = proc.communicate(None if stdin is None else stdin.encode(), timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
            timed_out = True
        return Result(proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
                      time.monotonic() - start, timed_out)

    # -- recording
    def add(self, cid, status, seconds=0.0, *, exit_code=None, error_code=None, data=None, reason=None):
        entry = {"id": cid, "status": status, "seconds": round(seconds, 3), "exitCode": exit_code,
                 "errorCode": error_code, "data": data or {}}
        if reason:
            entry["reason"] = reason
        self.checks.append(entry)
        print(f"[{status}] {cid} {entry['seconds']:.3f}s" + (f" ({error_code or reason})" if status != "pass" else ""),
              file=sys.stderr)

    def skip(self, cid, reason):
        self.add(cid, "skip", reason=reason)

    def status(self, cid):
        return next((item["status"] for item in self.checks if item["id"] == cid), None)

    def command(self, cid, argv, env, judge, *, stdin=None, timeout=READ_TIMEOUT):
        """Run one command and record pass/fail. Output is parsed, never stored."""
        result = self.run(argv, env, stdin=stdin, timeout=timeout)
        parsed = parse_json(result.out)
        error_code = "timeout" if result.timed_out else None
        if error_code is None and isinstance(parsed, dict) and isinstance(parsed.get("code"), str):
            error_code = safe_code(parsed["code"])
        try:
            ok, data = judge(result, parsed)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            ok, data, error_code = False, {}, error_code or "unexpected-output"
        if ok:
            error_code = None
        elif error_code is None:
            error_code = f"exit-{result.code}" if result.code else "check-failed"
        self.add(cid, "pass" if ok else "fail", result.seconds, exit_code=result.code, error_code=error_code, data=data)
        if not ok:
            tail = (result.err or result.out).strip()[-400:]
            if tail:
                print(f"    {cid}: {tail}", file=sys.stderr)
        return parsed, ok

    # -- judges
    def doctor(self, result, doc):
        capabilities = {f"capability.{name}": safe_code(item["state"]) for name, item in doc["capabilities"].items()
                        if SAFE.fullmatch(name)}
        diagnostics = doc["readiness"]["diagnostics"]
        data = {"configValid": doc["config"]["valid"], "stage": safe_code(doc["readiness"]["stage"]),
                "stageReason": safe_code(doc["readiness"]["reason"]), "retrievalReady": diagnostics["retrieval"]["ready"],
                "lifecycleState": safe_code(diagnostics["lifecycle"]["state"]),
                "unfinishedBatches": doc["batches"]["unfinishedCount"],
                "pythonSupported": doc["dependencies"]["pythonSupported"], **capabilities}
        return result.code == 0 and doc["config"]["valid"] is True, data

    def search(self, query):
        def judge(result, found):
            paths = [item["path"] for item in found["results"]]
            data = {"queryHash": sha(query), "results": len(paths), "pathsHash": sha("\n".join(paths)),
                    "freshness": safe_code(found.get("freshness")), "fallback": safe_code(found.get("fallback")),
                    "retrievalPending": bool(found.get("retrievalPending"))}
            return result.code == 0, data
        return judge

    def lint_judge(self, result, report):
        data = {f"summary.{key}": value for key, value in report["summary"].items()
                if SAFE.fullmatch(key) and isinstance(value, int)}
        data.update({f"category.{key}": value for key, value in report["summary"]["category_counts"].items()
                     if SAFE.fullmatch(key) and isinstance(value, int)})
        return result.code == 0, data

    # -- corpus
    def pages(self):
        found = []
        wiki = os.path.join(self.vault, "wiki")
        for directory, dirs, files in os.walk(wiki):
            dirs[:] = sorted(name for name in dirs if not name.startswith("."))
            for name in files:
                full = os.path.join(directory, name)
                if name.casefold().endswith(".md") and name.casefold() not in RESERVED and not os.path.islink(full):
                    found.append(Path(full).relative_to(self.vault).as_posix())
        return sorted(found)

    def derive_query(self, relative):
        import yaml
        try:
            with open(os.path.join(self.vault, relative), "rb") as handle:
                text = handle.read(8192).decode("utf-8", "replace")
        except OSError:
            return None
        body = text
        title = None
        if text.startswith("---\n"):
            end = text.find("\n---", 4)
            if end != -1:
                body = text[end + 4:]
                try:
                    front = yaml.safe_load(text[4:end])
                except yaml.YAMLError:
                    front = None
                if isinstance(front, dict) and isinstance(front.get("title"), str):
                    title = front["title"]
        if not (title or "").strip():
            heading = re.search(r"^#{1,6}\s+(.+?)\s*$", body, re.MULTILINE)
            title = heading.group(1) if heading else Path(relative).stem.replace("-", " ").replace("_", " ")
        title = " ".join(title.split())[:MAX_QUERY_CHARS]
        return title or None

    def queries(self, pages):
        if self.args.queries_file:
            raw = Path(self.args.queries_file).read_text(encoding="utf-8").splitlines()
            found = [" ".join(line.split())[:MAX_QUERY_CHARS] for line in raw if line.strip()]
            source = "file"
        else:
            found = [query for query in (self.derive_query(page) for page in pages[:MAX_QUERIES]) if query]
            source = "derived"
        unique = list(dict.fromkeys(found))[:MAX_QUERIES if source == "derived" else 50]
        return unique, source

    # ---------------------------------------------------------- phases
    def read_only(self, pages, queries):
        env = self.env(self.make_config("read-config", self.vault))
        doctor, ok = self.command("ro.doctor", [*self.cli, "doctor", "--json"], env, self.doctor)
        self.source_batches_clean = ok and all(doctor["batches"].get(key) == 0
                                               for key in ("unfinishedCount", "unreadable"))
        for number, query in enumerate(queries, 1):
            self.command(f"ro.search.{number}", [*self.cli, "search", "--json", "--", query], env, self.search(query))
        for number, page in enumerate(pages[:SAMPLE_PAGES], 1):
            self.outline_and_read(number, page, env)
        self.command("ro.lint", [*self.lint, self.vault, "--format", "json", "--as-of", self.today], env, self.lint_judge)
        self.skip("ro.source-check", "requires --root-id and --source-root (owner data)")
        if not self.jq:
            for number in range(1, min(3, max(1, len(queries))) + 1):
                self.skip(f"ro.recall.{number}", "jq not installed (the hook requires it)")
            return
        for number, query in enumerate((queries or ["wiki"])[:3], 1):
            self.command(f"ro.recall.{number}", [*self.hook, "recall"], env, self.recall_judge,
                         stdin=json.dumps({"prompt": query}))

    def recall_judge(self, result, output):
        text = result.out.strip()
        if result.code != 0:
            return False, {}
        if not text:
            return True, {"emitted": False}
        context = output["hookSpecificOutput"]["additionalContext"]
        return isinstance(context, str), {"emitted": True, "bytes": len(text.encode()), "outputHash": sha(text)}

    def outline_and_read(self, number, page, env):
        cid = f"ro.outline.{number}"
        outline, ok = self.command(cid, [*self.cli, "outline", "--vault", self.vault, "--page", page, "--json"], env,
                                   self.outline_judge)
        if not ok:
            self.skip(f"ro.read-span.{number}", f"blocked-by:{cid}")
            self.skip(f"ro.read-section.{number}", f"blocked-by:{cid}")
            return
        digest, chars, entries = outline["sourceHash"], outline["sourceChars"], outline["entries"]
        base = [*self.cli, "read", "--vault", self.vault, "--page", page, "--expected-hash", digest, "--json"]
        if chars:
            self.command(f"ro.read-span.{number}", [*base, "--start", "0", "--end", str(min(chars, 2000))], env, self.read_judge)
        else:
            self.skip(f"ro.read-span.{number}", "empty-page")
        entry = next((item for item in entries if item.get("kind") == "heading"), entries[0] if entries else None)
        if entry:
            self.command(f"ro.read-section.{number}", [*base, "--section", entry["id"]], env, self.read_judge)
        else:
            self.skip(f"ro.read-section.{number}", "no-outline-entries")

    @staticmethod
    def outline_judge(result, outline):
        digest = outline["sourceHash"]
        data = {"entries": len(outline["entries"]), "sourceChars": outline["sourceChars"], "sourceHash": digest,
                "hasMore": outline.get("nextOffset") is not None}
        return result.code == 0 and bool(HEX64.fullmatch(digest)), data

    @staticmethod
    def read_judge(result, read):
        data = {"chars": len(read["text"]), "truncated": bool(read["truncated"]), "textHash": sha(read["text"])}
        return result.code == 0, data

    def clone_vault(self):
        start = time.monotonic()
        source = f"{self.vault}/."
        mode = "apfs-clone"
        copy = subprocess.run(["cp", "-c", "-R", source, self.clone], capture_output=True, check=False)
        if copy.returncode:
            print("warning: cp -c (APFS clone) failed; falling back to a full copy (slower, uses disk space)", file=sys.stderr)
            for child in Path(self.clone).iterdir():
                shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
            mode = "copy"
            copy = subprocess.run(["cp", "-R", "-p", source, self.clone], capture_output=True, check=False)
        ok = copy.returncode == 0 and (Path(self.clone) / "wiki").is_dir()
        self.add("write.clone", "pass" if ok else "fail", time.monotonic() - start,
                 exit_code=copy.returncode, error_code=None if ok else "clone-failed", data={"cloneMode": mode})
        return ok and self.isolate_clone_batch_history() and self.rebind_clone_state(), mode

    def isolate_clone_batch_history(self):
        # Prior approvals are bound to their original vault and config. Do not
        # rebind or replay them against the copy used by the synthetic write suite.
        root = Path(self.clone)
        history = root / ".vault-meta" / "lifecycle" / "batches"
        if any(path.is_symlink() for path in (history, *history.parents[:2])):
            self.add("write.clone-batches", "fail", 0.0, error_code="unsafe-clone-batch-history")
            return False
        if not history.exists():
            return True
        if not history.is_dir() or not self.source_batches_clean:
            self.add("write.clone-batches", "fail", 0.0, error_code="source-batch-history-not-clean")
            return False
        history.rename(self.work / "source-batch-history")
        return True

    def rebind_clone_state(self):
        # Lifecycle state records the absolute vault root and refuses any other path, so the
        # copied state would reject every clone write. Rebind it to the clone only when no
        # capture is pending: pending entries describe work that belongs to the real vault.
        state_path = Path(self.clone) / ".vault-meta" / "lifecycle" / "state.json"
        if not state_path.is_file():
            return True
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("pending"):
            self.add("write.clone-state", "fail", 0.0, error_code="real-vault-has-pending-lifecycle-work")
            return False
        state["vault"] = os.path.realpath(self.clone)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.add("write.clone-state", "pass", 0.0, data={"rebound": True})
        return True

    def write_suite(self, pages):
        env = self.env(self.make_config("clone-config", self.clone))
        clone = self.clone
        token = secrets.token_hex(4)
        directory = os.path.dirname(pages[0]) if pages else "wiki"
        hook_rel = f"{directory}/rvc-hook-{token}.md"
        batch_rel = f"{directory}/rvc-batch-{token}.md"
        hook_word, batch_word = f"rvchook{token}", f"rvcbatch{token}"
        page_text = lambda word: f"---\ntype: note\n---\n# Real vault check {word}\n\nSynthetic page {word}.\n"

        def payload(tool_id, relative):
            return json.dumps({"session_id": SESSION, "tool_use_id": tool_id, "tool_name": "Write",
                               "tool_input": {"file_path": f"{clone}/{relative}", "content": page_text(hook_word)}})

        def hook_clean(result, _):
            return result.code == 0 and not result.out.strip(), {}

        def hook_denied(result, output):
            decision = output["hookSpecificOutput"]["permissionDecision"]
            return result.code == 0 and decision == "deny", {"decision": safe_code(decision)}

        def hook_status(result, _):
            word = result.out.strip()
            return result.code == 0 and word in {"synced", "clean"}, {"status": safe_code(word)}

        def search_finds(word, relative):
            def judge(result, found):
                paths = [item["path"] for item in found["results"]]
                return (result.code == 0 and relative in paths and found["freshness"] == "current-by-hash",
                        {"results": len(paths), "freshness": safe_code(found["freshness"])})
            return judge

        def needs(cid, *others):
            blocked = [other for other in others if self.status(other) != "pass"]
            if blocked:
                self.skip(cid, f"blocked-by:{blocked[0]}")
            return not blocked

        self.command("write.hook-prewrite-new-page", [*self.hook, "prewrite"], env, hook_clean,
                     stdin=payload("rvc-tool-1", hook_rel))
        self.command("write.hook-prewrite-index-denied", [*self.hook, "prewrite"], env, hook_denied,
                     stdin=payload("rvc-tool-2", "wiki/index.md"))
        if needs("write.hook-postwrite", "write.hook-prewrite-new-page"):
            Path(f"{clone}/{hook_rel}").write_text(page_text(hook_word), encoding="utf-8")
            self.command("write.hook-postwrite", [*self.hook, "postwrite"], env, hook_clean,
                         stdin=payload("rvc-tool-1", hook_rel))
        if needs("write.lifecycle-finalize", "write.hook-postwrite"):
            self.command("write.lifecycle-finalize", [*self.hook, "finalize", "--owner", f"claude:{SESSION}"], env, hook_status,
                         timeout=BUILD_TIMEOUT)
            self.command("write.hook-page-searchable", [*self.cli, "search", "--json", "--", hook_word], env,
                         search_finds(hook_word, hook_rel))
        bundle = self.work / "batch-bundle.json"
        bundle.write_text(json.dumps({"version": 1, "operations": [
            {"path": batch_rel, "expectedHash": None, "content": page_text(batch_word)}]}))
        inspected, _ = self.command("write.batch-inspect", [*self.cli, "batch-inspect", "--bundle", str(bundle), "--json"], env,
                                    lambda r, out: (r.code == 0 and bool(HEX64.fullmatch(out["planHash"])),
                                                    {"targets": len(out["targets"])}))
        applied = None
        if needs("write.batch-apply", "write.batch-inspect"):
            applied, _ = self.command("write.batch-apply", [*self.cli, "batch-apply", "--bundle", str(bundle),
                                                            "--plan-hash", inspected["planHash"], "--json"], env,
                                      lambda r, out: (r.code == 0 and out["phase"] == "complete" and not out["noop"],
                                                      {"phase": safe_code(out["phase"])}), timeout=BUILD_TIMEOUT)
        if needs("write.batch-recover", "write.batch-apply"):
            self.command("write.batch-recover", [*self.cli, "batch-recover", "--batch-id", applied["batchId"], "--json"], env,
                         lambda r, out: (r.code == 0 and out["phase"] == "complete", {"phase": safe_code(out["phase"])}))
        self.command("write.lifecycle-sync", [*self.hook, "finalize"], env, hook_status, timeout=BUILD_TIMEOUT)
        self.command("write.index-rebuild", [*self.cli, "build", "--json"], env,
                     lambda r, out: (r.code == 0 and out["indexed"] > 0 and not out.get("error"), {"indexed": out["indexed"]}),
                     timeout=BUILD_TIMEOUT)
        if needs("write.batch-page-searchable", "write.batch-apply", "write.index-rebuild"):
            self.command("write.batch-page-searchable", [*self.cli, "search", "--json", "--", batch_word], env,
                         search_finds(batch_word, batch_rel))

        def clean_doctor(result, doc):
            ok, data = self.doctor(result, doc)
            return ok and data["lifecycleState"] == "clean" and data["retrievalReady"] is True and data["unfinishedBatches"] == 0, data

        self.command("write.doctor", [*self.cli, "doctor", "--json"], env, clean_doctor)
        self.command("write.lint", [*self.lint, clone, "--format", "json", "--as-of", self.today], env, self.lint_judge)

    # ------------------------------------------------------- integrity
    def integrity(self, cid, before):
        start = time.monotonic()
        try:
            after = snapshot(self.vault)
        except OSError as exc:
            self.add(cid, "fail", time.monotonic() - start, error_code=safe_code(f"snapshot-{type(exc).__name__}"))
            return None
        changes, counts = diff_snapshots(before, after)
        ok = not changes
        self.add(cid, "pass" if ok else "fail", time.monotonic() - start, error_code=None if ok else "vault-changed",
                 data={"entries": len(after), "digest": tree_digest(after), **counts})
        if changes:
            print(f"VAULT CHANGED ({len(changes)} paths; the vault must stay untouched):", file=sys.stderr)
            for line in changes[:200]:
                print(f"  {line}", file=sys.stderr)
            if len(changes) > 200:
                print(f"  ... and {len(changes) - 200} more", file=sys.stderr)
        return after


# ----------------------------------------------------------------- compare
def short(value):
    return value[:12] if isinstance(value, str) and HEX64.fullmatch(value) else value


def compare(base: dict, current: dict) -> list[str]:
    lines = []
    old, new = base.get("run", {}), current.get("run", {})
    lines.append(f"baseline {old.get('revision')} ({old.get('branch')}) -> current {new.get('revision')} ({new.get('branch')})")
    if base.get("schemaVersion") != current.get("schemaVersion"):
        lines.append(f"SCHEMA  {base.get('schemaVersion')} -> {current.get('schemaVersion')}: comparison may be incomplete")
    if base.get("vault", {}).get("treeDigest") != current.get("vault", {}).get("treeDigest"):
        lines.append("VAULT   tree digest differs: the vault changed between runs or is a different vault")
    if base.get("queries", {}).get("hash") != current.get("queries", {}).get("hash"):
        lines.append("QUERIES query sets differ: search comparisons are not like-for-like")
    before = {item["id"]: item for item in base.get("checks", [])}
    after = {item["id"]: item for item in current.get("checks", [])}
    differences = 0
    for cid in sorted(set(before) | set(after)):
        if cid not in before or cid not in after:
            lines.append(f"ONLY    {cid}: present only in the {'current' if cid in after else 'baseline'} summary")
            differences += 1
            continue
        a, b = before[cid], after[cid]
        if a["status"] != b["status"]:
            lines.append(f"STATUS  {cid}: {a['status']} -> {b['status']}")
            differences += 1
        if a.get("errorCode") != b.get("errorCode"):
            lines.append(f"ERROR   {cid}: {a.get('errorCode')} -> {b.get('errorCode')}")
            differences += 1
        for key in sorted(set(a.get("data", {})) | set(b.get("data", {}))):
            x, y = a.get("data", {}).get(key), b.get("data", {}).get(key)
            if x != y and key != "digest":
                label = "RESULTS" if key == "pathsHash" else "DATA   "
                lines.append(f"{label} {cid}.{key}: {short(x)} -> {short(y)}")
                differences += 1
        if max(a["seconds"], b["seconds"]) >= 0.05 and a["seconds"] > 0 and b["seconds"] > 0:
            ratio = b["seconds"] / a["seconds"]
            if ratio >= 1.5 or ratio <= 1 / 1.5:
                lines.append(f"TIME    {cid}: {a['seconds']:.3f}s -> {b['seconds']:.3f}s (x{ratio:.2f})")
                differences += 1
    total = (base.get("totals", {}).get("seconds"), current.get("totals", {}).get("seconds"))
    if all(total):
        lines.append(f"TOTAL   {total[0]:.1f}s -> {total[1]:.1f}s (x{total[1] / total[0]:.2f})")
    lines.append("no differences in status, results, error codes or timings" if not differences else f"{differences} difference(s)")
    return lines


# -------------------------------------------------------------------- main
def revision(repo):
    def git(*argv):
        try:
            done = subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True, check=False, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() or None if done.returncode == 0 else None
    return git("rev-parse", "--short", "HEAD"), git("symbolic-ref", "--short", "-q", "HEAD")


def inside(child, parent):
    return os.path.commonpath([child, parent]) == parent


def main():
    parser = argparse.ArgumentParser()
    for name in ("repo", "vault", "clone", "work", "python", "summary-out"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--compare")
    parser.add_argument("--queries-file")
    args = parser.parse_args()
    out_dir = os.path.realpath(os.path.dirname(args.summary_out))
    if not os.path.isdir(out_dir):
        print("summary directory does not exist", file=sys.stderr)
        return 2
    for tree, label in ((args.vault, "the vault"), (args.repo, "the repository")):
        if inside(out_dir, tree):
            print(f"the summary must not be written inside {label}", file=sys.stderr)
            return 2
    if inside(args.repo, args.vault) or inside(args.vault, args.repo):
        print("the vault and the repository must be separate trees", file=sys.stderr)
        return 2
    baseline = None
    if args.compare:
        baseline = parse_json(Path(args.compare).read_text(encoding="utf-8")) if Path(args.compare).is_file() else None
        if not isinstance(baseline, dict) or not isinstance(baseline.get("checks"), list):
            print("--compare needs a summary file written by this script", file=sys.stderr)
            return 2
    if args.queries_file and not Path(args.queries_file).is_file():
        print("--queries-file is not a file", file=sys.stderr)
        return 2

    check = Check(args)
    head, branch = revision(args.repo)
    summary: dict = {"schemaVersion": SCHEMA, "tool": "real-vault-check",
                     "run": {"startedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "revision": head, "branch": branch, "python": sys.version.split()[0],
                             "cliEntry": "node" if check.node else "python", "lintAsOf": check.today}}
    print("snapshotting the vault (read-only) ...", file=sys.stderr)
    start = time.monotonic()
    before = snapshot(args.vault)
    before_digest = tree_digest(before)
    kinds = [kind for kind, _, _ in before.values()]
    pages = check.pages()
    queries, source = check.queries(pages)
    summary["vault"] = {"pages": len(pages), "entries": len(before), "files": kinds.count("file"),
                        "symlinks": kinds.count("symlink"), "dirs": kinds.count("dir"),
                        "treeDigest": before_digest, "snapshotSeconds": round(time.monotonic() - start, 3)}
    summary["queries"] = {"source": source, "count": len(queries), "hash": sha("\n".join(queries))}
    if not pages:
        print("the vault has no eligible wiki pages: outline/read/search checks have nothing to run", file=sys.stderr)
    try:
        check.read_only(pages, queries)
        check.integrity("integrity.after-read-only", before)
        cloned, mode = check.clone_vault()
        summary["clone"] = {"mode": mode}
        if cloned:
            check.write_suite(pages)
        check.integrity("integrity.final", before)
    finally:
        failed = sum(item["status"] == "fail" for item in check.checks)
        summary["checks"] = check.checks
        summary["totals"] = {"pass": sum(item["status"] == "pass" for item in check.checks), "fail": failed,
                             "skip": sum(item["status"] == "skip" for item in check.checks),
                             "seconds": round(time.monotonic() - check.started, 3)}
        summary["result"] = "pass" if not failed and check.checks else "fail"
        partial = f"{args.summary_out}.partial"
        Path(partial).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(partial, args.summary_out)
    print(f"summary: {args.summary_out}")
    print(f"result: {summary['result']} ({summary['totals']['pass']} pass, {failed} fail, {summary['totals']['skip']} skip)")
    if baseline is not None:
        print("--- comparison with baseline ---")
        print("\n".join(compare(baseline, summary)))
    return 0 if summary["result"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
PY

extra=()
[ -z "$compare" ] || extra+=(--compare "$compare")
[ -z "$queries_file" ] || extra+=(--queries-file "$queries_file")
# ${extra[@]+...} keeps an empty array valid under `set -u` on macOS's bash 3.2.
"$python" -B "$helper" --repo "$repo" --vault "$vault" --clone "$clone" --work "$work" \
  --python "$python" --summary-out "$summary_out" ${extra[@]+"${extra[@]}"}
