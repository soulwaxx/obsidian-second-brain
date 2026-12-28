#!/usr/bin/env python3
"""Disposable regression suite for the durable wiki batch/log state machine."""

import json
import os
from datetime import datetime as RealDateTime
from pathlib import Path
import argparse
import subprocess
import string
import sys
import tempfile
import time
from urllib.parse import quote, unquote
from unittest.mock import patch

SOURCE_ROOT = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("OSB_TEST_PACKAGE_ROOT", SOURCE_ROOT)).resolve(strict=True)
HELPER = ROOT / "scripts/wiki_lifecycle.py"
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"
BM25 = ROOT / "scripts/bm25-index.py"
RETRIEVE = ROOT / "scripts/obsidian-second-brain.py"
sys.path.insert(0, str(ROOT / "scripts"))
import wiki_lifecycle

assert Path(wiki_lifecycle.__file__).resolve() == HELPER.resolve(), (
    f"lifecycle import escaped selected package root: {wiki_lifecycle.__file__}"
)


def run(*args: object, ok: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run([sys.executable, *map(str, args)], cwd=cwd, text=True, capture_output=True)
    if ok and result.returncode:
        raise AssertionError(f"command failed: {args}\n{result.stdout}\n{result.stderr}")
    if not ok and result.returncode == 0:
        raise AssertionError(f"command unexpectedly passed: {args}")
    return result


def page(title: str, body: str | None = None) -> str:
    body = body or title
    return f"---\ntype: note\ntitle: {title}\nlast_updated: 2026-01-01\n---\n# {title}\n\n{body}\n"


def baseline_log_bullet(verb: str, rel: str) -> str:
    prose = {"Creation": "Added", "Update": "Revised"}
    label = "".join(("\\n" if ch == "\\n" else "\\r" if ch == "\\r" else "\\" + ch if ch in string.punctuation else ch) for ch in rel)
    return f"* **{verb}**: {prose[verb]} [{label}](/{quote(rel)})."


def setup(root: Path, ignored: bool = True) -> tuple[Path, Path]:
    vault = root / "vault"
    caller = root / "caller"
    (vault / "wiki").mkdir(parents=True)
    caller.mkdir()
    (vault / "wiki/base.md").write_text(page("Base"))
    (vault / "wiki/log.md").write_text("# Directory Update Log\n\n## 2020-01-01\n* Historical entry.\n")
    if ignored:
        (vault / ".gitignore").write_text("/.vault-meta/\n")
    subprocess.run(["git", "-C", str(vault), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.name", "fixture"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(vault), "config", "core.excludesFile", os.devnull], check=True)
    run(MIDDLEWARE / "sync.py", vault)
    subprocess.run(["git", "-C", str(vault), "add", "wiki"] + ([".gitignore"] if (vault / ".gitignore").exists() else []), check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-qm", "baseline"], check=True)
    return vault, caller


def capture(vault: Path, caller: Path, target: Path) -> None:
    run(HELPER, "capture", "--vault", vault, "--cwd", caller, "--path", target)


def capture_owned(vault: Path, caller: Path, target: Path, owner: str, tool: str) -> None:
    run(HELPER, "capture", "--vault", vault, "--cwd", caller, "--path", target,
        "--owner", owner, "--tool", tool)


def record(vault: Path, caller: Path, target: Path, ok: bool = True) -> subprocess.CompletedProcess:
    return run(HELPER, "record", "--vault", vault, "--cwd", caller, "--path", target,
               "--validator", MIDDLEWARE / "validate.py", ok=ok)


def record_owned(vault: Path, caller: Path, target: Path, owner: str, tool: str) -> subprocess.CompletedProcess:
    return run(HELPER, "record", "--vault", vault, "--cwd", caller, "--path", target,
               "--validator", MIDDLEWARE / "validate.py", "--owner", owner, "--tool", tool)


def finalize(vault: Path, ok: bool = True, retrieve: bool = False) -> subprocess.CompletedProcess:
    args = [HELPER, "finalize", "--vault", vault, "--middleware", MIDDLEWARE]
    if retrieve:
        args += ["--retrieval-script", BM25]
    return run(*args, ok=ok)


def finalize_owner(vault: Path, owner: str, *, recover: bool = False, children: bool = False,
                   ok: bool = True) -> subprocess.CompletedProcess:
    args = [HELPER, "finalize", "--vault", vault, "--middleware", MIDDLEWARE]
    args += ["--recover-owner", owner] if recover else ["--owner", owner]
    if children:
        args.append("--recover-children")
    return run(*args, ok=ok)


def add_owned_pending(vault: Path, target: Path, owner: str, tool: str) -> None:
    """Add a settled changed entry beside existing ones, as concurrent sessions could leave."""
    state_path = vault / ".vault-meta/lifecycle/state.json"
    state = json.loads(state_path.read_text())
    key = str(target.resolve())
    state["pending"][key] = {"existed": False, "before": None, "changed": True,
                             "after": wiki_lifecycle.digest(target.resolve()), "path": key,
                             "captures": {owner: {tool: "settled"}}}
    state_path.write_text(json.dumps(state))


def fail_after_first_sync(vault: Path) -> None:
    args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(MIDDLEWARE), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "safe_log_update", side_effect=wiki_lifecycle.LifecycleError("injected log failure")):
        try:
            wiki_lifecycle.finalize(args)
        except wiki_lifecycle.LifecycleError:
            return
    raise AssertionError("injected log failure did not fail finalization")


with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-test-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    head = subprocess.check_output(["git", "-C", str(vault), "rev-parse", "HEAD"], text=True).strip()

    # Creation snapshots are captured before writes; postwrite queues but does not publish.
    created = vault / "wiki" / "brand-new.md"
    capture(vault, caller, created)
    created.write_text(page("UniqueSearchTerm Quasar"))
    assert record(vault, caller, created).stdout.strip() == "pending"
    assert "brand-new.md" not in (vault / "wiki/index.md").read_text()
    assert subprocess.check_output(["git", "-C", str(vault), "rev-parse", "HEAD"], text=True).strip() == head
    finalize(vault, retrieve=True)
    assert "[UniqueSearchTerm Quasar](./brand-new.md)" in (vault / "wiki/index.md").read_text()
    log = (vault / "wiki/log.md").read_text()
    assert "**Creation**" in log and "(./brand-new.md)" in log and "Historical entry." in log
    assert log.count("(./brand-new.md)") == 1
    # Crash/retry after log publication must be idempotent, and an empty retry is a no-op.
    finalize(vault)
    assert (vault / "wiki/log.md").read_text().count("(./brand-new.md)") == 1
    assert subprocess.check_output(["git", "-C", str(vault), "rev-parse", "HEAD"], text=True).strip() == head

    # A real deletion is logged without a missing-target link. The old creation
    # link remains as historical evidence and is the sole allowed dangling link.
    removed = vault / "wiki/deletion-history.md"
    capture(vault, caller, removed)
    removed.write_text(page("Deletion History"))
    record(vault, caller, removed)
    finalize(vault)
    created_history = (vault / "wiki/log.md").read_text()
    assert "**Creation**" in created_history and "(./deletion-history.md)" in created_history
    capture(vault, caller, removed)
    removed.unlink()
    assert record(vault, caller, removed).stdout.strip() == "pending"
    finalize(vault)
    deletion_log = (vault / "wiki/log.md").read_text()
    assert "**Deletion**: Removed deletion\\-history\\.md." in deletion_log
    assert "**Update**: Revised [deletion-history.md](./deletion-history.md)" not in deletion_log
    assert deletion_log.count("(./deletion-history.md)") == 1
    assert "deletion-history.md" not in (vault / "wiki/index.md").read_text()
    state = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
    assert not state["pending"]
    lint = json.loads(run(MIDDLEWARE / "lint.py", vault, "--format", "json").stdout)
    historical_dead = [item for item in lint["dead_links"] if item["source"] == "wiki/log.md"]
    assert len(historical_dead) == 1, historical_dead
    assert historical_dead[0]["target"] == "./deletion-history.md"
    log_after_delete = (vault / "wiki/log.md").read_bytes()
    finalize(vault)
    assert (vault / "wiki/log.md").read_bytes() == log_after_delete
    assert (vault / "wiki/log.md").read_text().count("**Deletion**") == 1

    # Deleting a path absent at both snapshots is a no-op.
    absent = vault / "wiki/never-created.md"
    capture(vault, caller, absent)
    assert record(vault, caller, absent).stdout.strip() == "clean"
    finalize(vault)
    assert "never-created.md" not in (vault / "wiki/log.md").read_text()

    # Unusual deletion paths use escaped plain text, never inline code that can
    # become multiline or a link that points at the removed target.
    odd_name = "odd`[x]\nname.md"
    odd = vault / "wiki" / odd_name
    capture(vault, caller, odd)
    odd.write_text(page("Odd Deletion Path"))
    record(vault, caller, odd)
    finalize(vault)
    capture(vault, caller, odd)
    odd.unlink()
    record(vault, caller, odd)
    finalize(vault)
    odd_label = "odd\\`\\[x\\]\\nname\\.md"
    odd_log = (vault / "wiki/log.md").read_text()
    assert f"**Deletion**: Removed {odd_label}." in odd_log
    assert "**Deletion**: Removed `odd" not in odd_log
    assert odd_log.count("(./odd%60%5Bx%5D%0Aname.md)") == 1

    # Existing content produces Update; a no-op write produces no pending/log entry.
    existing = vault / "wiki/base.md"
    capture(vault, caller, existing)
    assert record(vault, caller, existing).stdout.strip() == "clean"
    finalize(vault)
    assert "(./base.md)" not in (vault / "wiki/log.md").read_text()
    capture(vault, caller, existing)
    existing.write_text(page("Base", "edited body"))
    record(vault, caller, existing)
    finalize(vault)
    assert "**Update**" in (vault / "wiki/log.md").read_text()
    assert (vault / "wiki/log.md").read_text().count("(./base.md)") == 1

    # A failure after atomic log publication keeps the batch retryable and preserves history.
    # Isolate the log so earlier batches using the real clock cannot affect date ordering.
    retry_vault, retry_caller = setup(root / "log-retry-fixture")
    retry_page = retry_vault / "wiki/log-retry.md"
    capture(retry_vault, retry_caller, retry_page); retry_page.write_text(page("Retry Log Failure")); record(retry_vault, retry_caller, retry_page)
    wrapper = root / "failing-middleware"
    wrapper.mkdir()
    (wrapper / "validate.py").symlink_to(MIDDLEWARE / "validate.py")
    marker = root / "sync-count"
    (wrapper / "sync.py").write_text(
        "import pathlib, subprocess, sys\n"
        f"real = {str(MIDDLEWARE / 'sync.py')!r}\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "count = int(marker.read_text()) if marker.exists() else 0\n"
        "result = subprocess.run([sys.executable, real, *sys.argv[1:]])\n"
        "marker.write_text(str(count + 1))\n"
        "raise SystemExit(1 if count == 1 else result.returncode)\n"
    )
    class DayOne:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 3, tzinfo=_tz)

    class DayTwo:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 4, tzinfo=_tz)

    finalize_args = type("FinalizeArgs", (), {"vault": str(retry_vault), "middleware": str(wrapper), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "datetime", DayOne):
        try:
            wiki_lifecycle.finalize(finalize_args)
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("injected second-sync failure did not fail finalization")
    assert "(./log-retry.md)" in (retry_vault / "wiki/log.md").read_text()
    assert "Historical entry." in (retry_vault / "wiki/log.md").read_text()
    pending_after_log = json.loads((retry_vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]
    assert pending_after_log and next(iter(pending_after_log.values()))["log_date"] == "2026-10-03"
    # A legitimate later batch moves the persisted retry date out of first
    # position; the retry must find/deduplicate the original date section.
    wiki_lifecycle.safe_log_update(retry_vault.resolve() / "wiki/log.md", [("Creation", "later-batch.md")], "2026-10-05")
    log_before_retry = (retry_vault / "wiki/log.md").read_bytes()
    with patch.object(wiki_lifecycle, "datetime", DayTwo):
        wiki_lifecycle.finalize(finalize_args)
    retry_log = (retry_vault / "wiki/log.md").read_text()
    assert retry_log.count("(./log-retry.md)") == 1
    assert retry_log.count("## 2026-10-03") == 1 and retry_log.count("## 2026-10-05") == 1
    assert "## 2026-10-04" not in retry_log
    assert (retry_vault / "wiki/log.md").read_bytes() == log_before_retry
    assert retry_log.index("## 2026-10-05") < retry_log.index("## 2026-10-03"), retry_log

    # A crash/missing tool_result is reconciled from the captured prewrite snapshot.
    missing_result = vault / "wiki/missing-result.md"
    capture(vault, caller, missing_result); missing_result.write_text(page("Missing Tool Result"))
    finalize(vault)
    assert "[Missing Tool Result](./missing-result.md)" in (vault / "wiki/index.md").read_text()
    assert "(./missing-result.md)" in (vault / "wiki/log.md").read_text()

    # If first sync publishes a creation but logging fails, deletion remains a
    # reconciliation batch and must remove stale navigation without phantom log entry.
    transient = vault / "wiki/transient.md"
    capture(vault, caller, transient); transient.write_text(page("Transient Publication")); record(vault, caller, transient)
    fail_after_first_sync(vault)
    assert "[Transient Publication](./transient.md)" in (vault / "wiki/index.md").read_text()
    transient.unlink()
    assert record(vault, caller, transient).stdout.strip() == "pending"
    finalize(vault)
    assert "transient.md" not in (vault / "wiki/index.md").read_text()
    assert "(./transient.md)" not in (vault / "wiki/log.md").read_text()

    # Reverting an update after partial publication similarly restores indexes
    # without treating the net no-op as another content update.
    baseline_bytes = existing.read_bytes()
    capture(vault, caller, existing); existing.write_text(page("Base", "temporary title/body"))
    record(vault, caller, existing)
    fail_after_first_sync(vault)
    existing.write_bytes(baseline_bytes)
    assert record(vault, caller, existing).stdout.strip() == "pending"
    finalize(vault)
    assert "[Base](./base.md)" in (vault / "wiki/index.md").read_text()
    assert (vault / "wiki/log.md").read_text().count("(./base.md)") == 1

    # Untouched historical invalid pages are diagnostics, not a vault-wide repair veto.
    historical_bad = vault / "wiki/historical-bad.md"
    historical_bad.write_text("# old malformed page\\n")
    untouched_repair = vault / "wiki/untouched-repair.md"
    capture(vault, caller, untouched_repair); untouched_repair.write_text(page("Repair With Historical Error")); record(vault, caller, untouched_repair)
    finalize(vault)
    assert "[Repair With Historical Error](./untouched-repair.md)" in (vault / "wiki/index.md").read_text()

    # An invalid member blocks the whole changed batch and retains valid sibling work.
    first, bad = vault / "wiki/first.md", vault / "wiki/bad.md"
    capture(vault, caller, first); first.write_text(page("First Batch")); record(vault, caller, first)
    capture(vault, caller, bad); bad.write_text("# invalid\n")
    record(vault, caller, bad, ok=False)
    index_before = (vault / "wiki/index.md").read_bytes()
    finalize(vault, ok=False)
    assert (vault / "wiki/index.md").read_bytes() == index_before
    assert (vault / ".vault-meta/lifecycle/state.json").exists()
    bad.write_text(page("Bad Repaired")); record(vault, caller, bad)
    finalize(vault)
    assert "[First Batch](./first.md)" in (vault / "wiki/index.md").read_text()
    assert "[Bad Repaired](./bad.md)" in (vault / "wiki/index.md").read_text()
    assert (vault / "wiki/log.md").read_text().count("(./first.md)") == 1

    # Deleted invalid pages can be removed and the remaining batch finalized.
    deleted = vault / "wiki/deleted.md"
    capture(vault, caller, deleted); deleted.write_text("# invalid then removed\n"); record(vault, caller, deleted, ok=False)
    capture(vault, caller, created); created.write_text(page("UniqueSearchTerm Quasar Updated")); record(vault, caller, created)
    deleted.unlink(); record(vault, caller, deleted)
    finalize(vault)

    # Newline and shell-special characters remain ordinary path data through JSON state.
    unusual = vault / "wiki" / "space ; $()\\nname.md"
    capture(vault, caller, unusual); unusual.write_text(page("Quoted Path")); record(vault, caller, unusual)
    finalize(vault)
    assert "Quoted Path" in (vault / "wiki/index.md").read_text()

    # Unrelated pre-staged/dirty files and an external commit are never changed by lifecycle.
    (vault / "unrelated.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(vault), "add", "unrelated.txt"], check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-qm", "external actor"], check=True)
    (vault / "unrelated.txt").write_text("external dirty\n")
    subprocess.run(["git", "-C", str(vault), "add", "unrelated.txt"], check=True)
    staged_before = subprocess.check_output(["git", "-C", str(vault), "diff", "--cached", "--name-only"], text=True)
    new_after_commit = vault / "wiki/after-external.md"
    capture(vault, caller, new_after_commit); new_after_commit.write_text(page("After External Commit")); record(vault, caller, new_after_commit); finalize(vault)
    assert subprocess.check_output(["git", "-C", str(vault), "diff", "--cached", "--name-only"], text=True) == staged_before
    assert "M  unrelated.txt" in subprocess.check_output(["git", "-C", str(vault), "status", "--porcelain"], text=True)
    assert subprocess.check_output(["git", "-C", str(vault), "rev-parse", "HEAD"], text=True).strip() != head

    # Package-owned retrieval works without any vault-local scripts directory.
    result = run(RETRIEVE, "search", "UniqueSearchTerm Quasar Updated", "--vault", vault)
    assert "brand-new.md" in result.stdout
    assert not (vault / "scripts").exists()

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-legacy-deletion-retry-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"
    capture(vault, caller, target)
    target.unlink()
    record(vault, caller, target)

    wrapper = root / "failing-middleware"
    wrapper.mkdir()
    (wrapper / "validate.py").symlink_to(MIDDLEWARE / "validate.py")
    marker = root / "sync-count"
    (wrapper / "sync.py").write_text(
        "import pathlib, subprocess, sys\n"
        f"real = {str(MIDDLEWARE / 'sync.py')!r}\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "count = int(marker.read_text()) if marker.exists() else 0\n"
        "result = subprocess.run([sys.executable, real, *sys.argv[1:]])\n"
        "marker.write_text(str(count + 1))\n"
        "raise SystemExit(1 if count == 1 else result.returncode)\n"
    )

    class LegacyRetryDay:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 6, tzinfo=_tz)

    args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(wrapper), "retrieval_script": None, "owner": None, "recover_owner": None})()
    current_log_update = wiki_lifecycle.safe_log_update

    def publish_legacy_update(log, entries, today):
        state_path = vault / ".vault-meta/lifecycle/state.json"
        state_before_log = json.loads(state_path.read_text())
        assert all(entry.get("log_format_version") == 1 for entry in state_before_log["pending"].values())
        legacy_entries = [("Update" if verb == "Deletion" else verb, rel) for verb, rel in entries]
        current_log_update(log, legacy_entries, today)
        # Simulate the pre-upgrade logger's leading-slash destination spelling.
        content = log.read_text()
        current_bullet = "[base\\.md](./base.md)."
        assert current_bullet in content
        log.write_text(content.replace(current_bullet, "[base\\.md](/base.md).", 1))
        state = json.loads(state_path.read_text())
        for entry in state["pending"].values():
            entry.pop("log_format_version", None)
        state_path.write_text(json.dumps(state))

    with patch.object(wiki_lifecycle, "datetime", LegacyRetryDay), patch.object(
            wiki_lifecycle, "safe_log_update", side_effect=publish_legacy_update):
        try:
            wiki_lifecycle.finalize(args)
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("injected second-sync failure did not retain deletion retry")
    log = vault / "wiki/log.md"
    old_update = "* **Update**: Revised [base\\.md](/base.md)."
    assert old_update in log.read_text()
    old_bytes = log.read_bytes()
    state_after_failure = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
    assert state_after_failure["pending"]
    legacy_entry = next(iter(state_after_failure["pending"].values()))
    assert legacy_entry["log_date"] == "2026-10-06" and "log_format_version" not in legacy_entry

    retry_args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(MIDDLEWARE), "retrieval_script": None, "owner": None, "recover_owner": None})()
    state_before_retry = (vault / ".vault-meta/lifecycle/state.json").read_bytes()
    try:
        wiki_lifecycle.finalize(retry_args)
    except wiki_lifecycle.LifecycleError as exc:
        assert "obsolete pending log retry" in str(exc)
    else:
        raise AssertionError("markerless retry must be refused")
    assert log.read_bytes() == old_bytes
    assert (vault / ".vault-meta/lifecycle/state.json").read_bytes() == state_before_retry

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-update-fails-before-log-delete-retry-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"
    capture(vault, caller, target)
    target.write_text(page("Base", "update failed before log publication"))
    record(vault, caller, target)

    def fail_log_publication(_log, _entries, _today):
        pending = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]
        entry = next(iter(pending.values()))
        assert entry.get("log_date") and entry.get("log_format_version") == 1
        raise wiki_lifecycle.LifecycleError("injected log publication failure")

    args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(MIDDLEWARE), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "safe_log_update", side_effect=fail_log_publication):
        try:
            wiki_lifecycle.finalize(args)
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("injected log publication failure did not retain update work")
    pending = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]
    entry = next(iter(pending.values()))
    assert entry.get("log_date") and entry.get("log_format_version") == 1

    capture(vault, caller, target)
    target.unlink()
    record(vault, caller, target)
    finalize(vault)
    log = (vault / "wiki/log.md").read_text()
    assert "**Deletion**: Removed base\\.md." in log
    assert "**Update**: Revised [base\\.md]" not in log
    assert "(./base.md)" not in log
    assert not json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-update-fails-after-log-delete-retry-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"
    capture(vault, caller, target)
    target.write_text(page("Base", "update logged before failure"))
    record(vault, caller, target)

    wrapper = root / "failing-middleware"
    wrapper.mkdir()
    (wrapper / "validate.py").symlink_to(MIDDLEWARE / "validate.py")
    marker = root / "sync-count"
    (wrapper / "sync.py").write_text(
        "import pathlib, subprocess, sys\n"
        f"real = {str(MIDDLEWARE / 'sync.py')!r}\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "count = int(marker.read_text()) if marker.exists() else 0\n"
        "result = subprocess.run([sys.executable, real, *sys.argv[1:]])\n"
        "marker.write_text(str(count + 1))\n"
        "raise SystemExit(1 if count == 1 else result.returncode)\n"
    )

    class UpdateRetryDay:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 8, tzinfo=_tz)

    args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(wrapper), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "datetime", UpdateRetryDay):
        try:
            wiki_lifecycle.finalize(args)
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("injected second-sync failure did not retain logged update")
        state = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
        retry_entry = next(iter(state["pending"].values()))
        assert retry_entry["log_date"] == "2026-10-08" and retry_entry["log_format_version"] == 1
        assert "**Update**: Revised [base\\.md](./base.md)." in (vault / "wiki/log.md").read_text()

        capture(vault, caller, target)
        target.unlink()
        record(vault, caller, target)
        retry_args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(MIDDLEWARE), "retrieval_script": None, "owner": None, "recover_owner": None})()
        wiki_lifecycle.finalize(retry_args)

    log = (vault / "wiki/log.md").read_text()
    assert log.count("**Update**") == 1
    assert log.count("**Deletion**") == 1
    assert "**Deletion**: Removed base\\.md." in log
    assert not json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-same-day-update-delete-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"

    class SameDay:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 7, tzinfo=_tz)

    finalize_args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(MIDDLEWARE), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "datetime", SameDay):
        capture(vault, caller, target)
        target.write_text(page("Base", "same-day edit"))
        record(vault, caller, target)
        wiki_lifecycle.finalize(finalize_args)
        assert "**Update**" in (vault / "wiki/log.md").read_text()

        capture(vault, caller, target)
        target.unlink()
        record(vault, caller, target)
        wiki_lifecycle.finalize(finalize_args)

    same_day_log = (vault / "wiki/log.md").read_text()
    assert same_day_log.count("## 2026-10-07") == 1, same_day_log
    assert "**Update**: Revised [base\\.md](./base.md)." in same_day_log
    assert "**Deletion**: Removed base\\.md." in same_day_log
    assert not json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-no-wiki-") as tmp:
    root = Path(tmp)
    vault = root / "selected-vault"
    caller = root / "ordinary-repo"
    vault.mkdir()
    caller.mkdir()
    ordinary = caller / "ordinary.py"
    ordinary.write_text("print('unrelated')\\n")
    capture(vault, caller, ordinary)
    assert not (vault / ".vault-meta").exists()

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-no-git-") as tmp:
    vault = Path(tmp) / "vault"
    caller = Path(tmp) / "caller"
    (vault / "wiki").mkdir(parents=True)
    caller.mkdir()
    (vault / "wiki/log.md").write_text("# Directory Update Log\\n")
    target = vault / "wiki/local-only.md"
    capture(vault, caller, target)
    target.write_text(page("No Git Wiki"))
    record(vault, caller, target)
    finalize(vault, retrieve=True)
    assert "[No Git Wiki](./local-only.md)" in (vault / "wiki/index.md").read_text()
    assert not (vault / ".git").exists()
    assert "local-only.md" in run(RETRIEVE, "search", "No Git Wiki", "--vault", vault).stdout

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-owned-capture-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"
    original_index = (vault / "wiki/index.md").read_bytes()
    original_log = (vault / "wiki/log.md").read_bytes()
    capture_owned(vault, caller, target, "writer-A", "tool-A")
    active_state = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
    target_key = str(target.resolve())
    before_digest = active_state["pending"][target_key]["before"]
    finalize_owner(vault, "reader-B", ok=False)
    assert json.loads((vault / ".vault-meta/lifecycle/state.json").read_text()) == active_state
    target.write_text("---\\ntype: note\\ntitle: Partial\\n")
    # An unrelated session's end owns nothing, so it is clean without settling the writer.
    assert finalize_owner(vault, "reader-B", recover=True).stdout.strip() == "clean"
    assert json.loads((vault / ".vault-meta/lifecycle/state.json").read_text()) == active_state
    assert (vault / "wiki/index.md").read_bytes() == original_index
    assert (vault / "wiki/log.md").read_bytes() == original_log
    finalize_owner(vault, "writer-A", ok=False)
    assert (json.loads((vault / ".vault-meta/lifecycle/state.json").read_text()) == active_state), \
        "ordinary finalize must not settle an active capture"
    target.write_text(page("Base", "settled update"))
    record_owned(vault, caller, target, "writer-A", "tool-A")
    settled = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
    assert settled["pending"][target_key]["before"] == before_digest
    finalize_owner(vault, "writer-A")
    assert "**Update**" in (vault / "wiki/log.md").read_text()
    assert "**Creation**" not in (vault / "wiki/log.md").read_text()
    assert not json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-owned-crash-recovery-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    target = vault / "wiki/base.md"
    capture_owned(vault, caller, target, "crashed-writer", "missing-result")
    target_key = str(target.resolve())
    before_digest = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"][target_key]["before"]
    target.write_text(page("Base", "finished before lost callback"))
    finalize_owner(vault, "crashed-writer", ok=False)
    assert json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"][target_key]["before"] == before_digest
    finalize_owner(vault, "crashed-writer", recover=True)
    assert "**Update**" in (vault / "wiki/log.md").read_text()
    assert not json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())["pending"]

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-owner-groups-") as tmp:
    root = Path(tmp)
    # Session-end recovery with only foreign work is clean and leaves it unchanged;
    # the ownerless manual CLI keeps refusing foreign work.
    vault, caller = setup(root / "foreign-only")
    state_path = vault / ".vault-meta/lifecycle/state.json"
    target = vault / "wiki/base.md"
    capture_owned(vault, caller, target, "Y", "tool-Y")
    target.write_text(page("Base", "foreign writer"))
    foreign_state = state_path.read_bytes()
    assert finalize_owner(vault, "X", recover=True).stdout.strip() == "clean"
    assert finalize_owner(vault, "X", recover=True, children=True).stdout.strip() == "clean"
    assert state_path.read_bytes() == foreign_state
    assert "another writer session" in finalize(vault, ok=False).stderr
    assert state_path.read_bytes() == foreign_state
    # Owned work mixed with foreign work is still refused without changes.
    other = vault / "wiki/x-owned.md"
    other.write_text(page("X Owned"))
    add_owned_pending(vault, other, "X", "tool-X")
    mixed_state = state_path.read_bytes()
    for children in (False, True):
        refused = finalize_owner(vault, "X", recover=True, children=children, ok=False)
        assert "another writer session" in refused.stderr and "Y" in refused.stderr
        assert state_path.read_bytes() == mixed_state
    assert "x-owned.md" not in (vault / "wiki/index.md").read_text()

    # A child capture (OWNER:child) is recovered only with --recover-children.
    vault, caller = setup(root / "child")
    state_path = vault / ".vault-meta/lifecycle/state.json"
    target = vault / "wiki/base.md"
    capture_owned(vault, caller, target, "X:child", "missing-result")
    target.write_text(page("Base", "child specialist edit"))
    child_state = state_path.read_bytes()
    assert finalize_owner(vault, "X", recover=True).stdout.strip() == "clean"
    assert state_path.read_bytes() == child_state
    assert finalize_owner(vault, "X", recover=True, children=True).stdout.strip() == "synced"
    assert "**Update**" in (vault / "wiki/log.md").read_text()
    assert not json.loads(state_path.read_text())["pending"]

    # The child prefix includes the separator: Xother is not a child of X.
    vault, caller = setup(root / "prefix")
    state_path = vault / ".vault-meta/lifecycle/state.json"
    target = vault / "wiki/base.md"
    capture_owned(vault, caller, target, "Xother", "tool-other")
    target.write_text(page("Base", "unrelated owner"))
    prefix_state = state_path.read_bytes()
    assert finalize_owner(vault, "X", recover=True, children=True).stdout.strip() == "clean"
    assert state_path.read_bytes() == prefix_state
    other = vault / "wiki/x-owned.md"
    other.write_text(page("X Owned"))
    add_owned_pending(vault, other, "X", "tool-X")
    refused = finalize_owner(vault, "X", recover=True, children=True, ok=False)
    assert "Xother" in refused.stderr

    # --recover-children only extends an explicit recovery owner.
    assert "requires --recover-owner" in run(HELPER, "finalize", "--vault", vault, "--middleware", MIDDLEWARE,
                                             "--owner", "X", "--recover-children", ok=False).stderr

    # A retrieval obligation left by a child is retried by its parent group only.
    vault, caller = setup(root / "child-retrieval")
    state_path = vault / ".vault-meta/lifecycle/state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"version": 1, "vault": str(vault.resolve()), "pending": {},
                                      "retrieval": {"owner": "X:child", "token": "child-refresh"}}))
    retry = [HELPER, "finalize", "--vault", vault, "--middleware", MIDDLEWARE, "--retrieval-script", BM25, "--recover-owner", "X"]
    assert run(*retry).stdout.strip() == "clean"
    assert json.loads(state_path.read_text())["retrieval"]["owner"] == "X:child"
    assert run(*retry, "--recover-children").stdout.strip() == "synced"
    assert "retrieval" not in json.loads(state_path.read_text())

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-ignore-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root, ignored=False)
    warnings = run(HELPER, "diagnose", "--vault", vault).stderr
    assert ".vault-meta/lifecycle/" in warnings and ".vault-meta/retrieval/" in warnings
    (vault / ".gitignore").write_text("/.vault-meta/lifecycle/\n!/.vault-meta/lifecycle/\n/.vault-meta/lifecycle/*\n!/.vault-meta/lifecycle/finalize.lock\n/.vault-meta/retrieval/\n")
    warnings = run(HELPER, "diagnose", "--vault", vault).stderr
    assert ".vault-meta/lifecycle/" in warnings and ".vault-meta/retrieval/" not in warnings
    assert "finalize.lock" in warnings, warnings
    linked = root / "selective-negation-worktree"
    subprocess.run(["git", "-C", str(vault), "worktree", "add", "-q", "-b", "selective-negation", str(linked)], check=True)
    linked_warnings = run(HELPER, "diagnose", "--vault", linked).stderr
    assert "finalize.lock" in linked_warnings

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-tracked-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    state_file = vault / ".vault-meta/lifecycle/state.json"
    cache_file = vault / ".vault-meta/retrieval/bm25.json"
    state_file.parent.mkdir(parents=True)
    cache_file.parent.mkdir(parents=True)
    state_file.write_text("tracked lifecycle state\\n")
    cache_file.write_text("tracked retrieval cache\\n")
    subprocess.run(["git", "-C", str(vault), "add", "-f", str(state_file.relative_to(vault)), str(cache_file.relative_to(vault))], check=True)
    subprocess.run(["git", "-C", str(vault), "commit", "-qm", "tracked derived state"], check=True)
    warnings = run(HELPER, "diagnose", "--vault", vault).stderr
    assert warnings.count("contains tracked Git state") == 2
    linked = root / "linked-worktree"
    subprocess.run(["git", "-C", str(vault), "worktree", "add", "-q", "-b", "linked-fixture", str(linked)], check=True)
    linked_warnings = run(HELPER, "diagnose", "--vault", linked).stderr
    assert linked_warnings.count("contains tracked Git state") == 2

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-log-swap-") as tmp:
    root = Path(tmp)
    wiki = (root / "wiki")
    outside = root / "outside"
    wiki.mkdir()
    wiki = wiki.resolve()
    outside.mkdir()
    (wiki / "log.md").write_text("# Directory Update Log\n\nHistorical wiki entry.\n")
    (outside / "log.md").write_text("KEEP OUTSIDE LOG\n")
    moved = root / "moved-wiki"
    original_create_temp = wiki_lifecycle.create_log_temp
    swapped = [False]
    observed = []

    def swap_parent(parent_fd):
        if not swapped[0]:
            wiki.rename(moved)
            wiki.symlink_to(outside, target_is_directory=True)
            swapped[0] = True
        fd, name = original_create_temp(parent_fd)
        observed.append(name)
        assert not list(outside.glob(".log-*")), "temporary must never be created in the swapped outside directory"
        assert list(moved.glob(".log-*")), "temporary should remain in the originally pinned wiki directory until cleanup"
        return fd, name

    with patch.object(wiki_lifecycle, "create_log_temp", swap_parent):
        try:
            wiki_lifecycle.safe_log_update(wiki / "log.md", [("Creation", "new.md")], "2026-10-04")
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("swapped wiki parent was accepted for log publication")
    assert (outside / "log.md").read_text() == "KEEP OUTSIDE LOG\n"
    assert "Historical wiki entry." in (moved / "log.md").read_text()
    assert not list(outside.glob(".log-*")), "swap-test wrote a temporary outside the original wiki"
    assert not list(moved.glob(".log-*")), "swap-test temporary was not cleaned through the pinned directory fd"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-log-race-") as tmp:
    wiki = (Path(tmp) / "wiki")
    wiki.mkdir()
    wiki = wiki.resolve()
    log = wiki / "log.md"
    log.write_text("# Directory Update Log\n\nOriginal history.\n")
    original_create_temp = wiki_lifecycle.create_log_temp

    def concurrent_edit(parent_fd):
        result = original_create_temp(parent_fd)
        log.write_text("# Directory Update Log\n\nConcurrent edit must survive.\n")
        return result

    with patch.object(wiki_lifecycle, "create_log_temp", concurrent_edit):
        try:
            wiki_lifecycle.safe_log_update(log, [("Creation", "new.md")], "2026-10-04")
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("concurrent log replacement was overwritten")
    assert "Concurrent edit must survive." in log.read_text()
    assert not list(wiki.glob(".log-*")), "concurrent-edit temporary was not cleaned"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-log-multiline-label-") as tmp:
    wiki = (Path(tmp) / "wiki")
    wiki.mkdir()
    wiki = wiki.resolve()
    log = wiki / "log.md"
    log.write_text("# Directory Update Log\n\nEarlier history.\n")
    label = "odd\nname[brackets]*.md"
    wiki_lifecycle.safe_log_update(log, [("Creation", label)], "2026-10-04")
    first = log.read_text()
    wiki_lifecycle.safe_log_update(log, [("Creation", label)], "2026-10-04")
    content = log.read_text()
    assert content.count("**Creation**") == 1
    assert "Earlier history." in content
    assert "odd\\nname\\[brackets\\]\\*\\.md" in content
    assert "(./odd%0Aname%5Bbrackets%5D%2A.md)" in content
    assert content == first, "retry of a newline/special label must be byte-for-byte idempotent"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-upgrade-retry-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    created = vault / "wiki/nested folder/naïve #?%[x].md"
    created.parent.mkdir()
    updated = vault / "wiki/base.md"
    for path in (created, updated):
        capture(vault, caller, path)
    created.write_text(page("Created target", "created"))
    updated.write_text(page("Base", "updated"))
    assert record(vault, caller, created).stdout.strip() == "pending"
    assert record(vault, caller, updated).stdout.strip() == "pending"
    marker = root / "sync-count"
    wrapper = root / "failing-middleware"
    wrapper.mkdir()
    (wrapper / "validate.py").symlink_to(MIDDLEWARE / "validate.py")
    (wrapper / "sync.py").write_text(
        "import pathlib, subprocess, sys\n"
        f"real = {str(MIDDLEWARE / 'sync.py')!r}\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "count = int(marker.read_text()) if marker.exists() else 0\n"
        "result = subprocess.run([sys.executable, real, *sys.argv[1:]])\n"
        "marker.write_text(str(count + 1))\n"
        "raise SystemExit(1 if count == 1 else result.returncode)\n"
    )
    class UpgradeDay:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 3, tzinfo=_tz)

    args = type("FinalizeArgs", (), {"vault": str(vault), "middleware": str(wrapper), "retrieval_script": None, "owner": None, "recover_owner": None})()
    with patch.object(wiki_lifecycle, "datetime", UpgradeDay):
        try:
            wiki_lifecycle.finalize(args)
        except wiki_lifecycle.LifecycleError:
            pass
        else:
            raise AssertionError("injected second-sync failure did not fail finalization")
    log = vault / "wiki/log.md"
    log_before_retry = log.read_bytes()
    class UpgradeRetryDay:
        @staticmethod
        def now(_tz):
            return RealDateTime(2026, 10, 5, tzinfo=_tz)

    with patch.object(wiki_lifecycle, "datetime", UpgradeRetryDay):
        wiki_lifecycle.finalize(args)
    assert log.read_bytes() == log_before_retry, "current retry must preserve published bullets byte-for-byte"
    state = json.loads((vault / ".vault-meta/lifecycle/state.json").read_text())
    assert not state["pending"], "successful upgrade retry must clear pending state"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-log-relative-links-") as tmp:
    vault_root = Path(tmp)
    wiki = vault_root / "wiki"
    wiki.mkdir()
    wiki = wiki.resolve()
    (vault_root / "root page.md").write_text("loose root decoy\n")
    (vault_root / "nested folder").mkdir()
    (vault_root / "nested folder/naïve #?%[x].md").write_text("loose root decoy\n")
    (wiki / "root page.md").write_text(page("Wiki page"))
    (wiki / "nested folder").mkdir()
    (wiki / "nested folder/naïve #?%[x].md").write_text(page("Nested wiki page"))
    log = wiki / "log.md"
    history = "# Directory Update Log\n\n## 2026-10-03\n* Historical entry, unchanged.\n"
    log.write_text(history)
    entries = [
        ("Creation", "root page.md"),
        ("Update", "nested folder/naïve #?%[x].md"),
    ]
    wiki_lifecycle.safe_log_update(log, entries, "2026-10-04")
    first = log.read_bytes()
    content = first.decode("utf-8")
    assert "[root page\\.md](./root%20page.md)" in content
    assert "[nested folder\\/naïve \\#\\?\\%\\[x\\]\\.md](./nested%20folder/na%C3%AFve%20%23%3F%25%5Bx%5D.md)" in content
    for encoded in ("root%20page.md", "nested%20folder/na%C3%AFve%20%23%3F%25%5Bx%5D.md"):
        assert (wiki / unquote(encoded)).resolve().is_relative_to(wiki)
        assert (wiki / unquote(encoded)).is_file()
    assert "* Historical entry, unchanged.\n" in content
    wiki_lifecycle.safe_log_update(log, entries, "2026-10-04")
    assert log.read_bytes() == first, "relative-link retry must be byte-for-byte idempotent"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-legacy-log-not-deduped-") as tmp:
    log = (Path(tmp) / "log.md").resolve()
    old = baseline_log_bullet("Creation", "base.md")
    log.write_text("# Directory Update Log\n\n## 2026-10-04\n" + old + "\n")
    wiki_lifecycle.safe_log_update(log, [("Creation", "base.md")], "2026-10-04")
    content = log.read_text()
    assert old in content
    assert "[base\\.md](./base.md)" in content
    before = log.read_bytes()
    wiki_lifecycle.safe_log_update(log, [("Creation", "base.md")], "2026-10-04")
    assert log.read_bytes() == before

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-log-identity-controls-") as tmp:
    log = (Path(tmp) / "log.md").resolve()
    rel = "nested folder/naïve #?%[x].md"
    old_creation = baseline_log_bullet("Creation", rel)
    same_day_other_verb = baseline_log_bullet("Update", rel)
    history = (
        "# Directory Update Log\n\n## 2026-10-03\n" + old_creation +
        "\n\n## 2026-10-04\n" + same_day_other_verb + "\n"
    )
    log.write_text(history)
    wiki_lifecycle.safe_log_update(log, [("Creation", rel), ("Creation", "new page.md")], "2026-10-04")
    updated = log.read_text()
    assert old_creation in updated
    assert same_day_other_verb in updated
    assert "* **Creation**: Added [nested folder\\/naïve \\#\\?\\%\\[x\\]\\.md](./nested%20folder/na%C3%AFve%20%23%3F%25%5Bx%5D.md)." in updated
    assert "* **Creation**: Added [new page\\.md](./new%20page.md)." in updated
    assert updated.count(old_creation) == 1

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-symlink-") as tmp:
    root = Path(tmp)
    vault, caller = setup(root)
    outside = root / "outside-state.json"
    outside.write_text("sentinel\\n")
    life = vault / ".vault-meta/lifecycle"
    life.mkdir(parents=True)
    (life / "state.json").symlink_to(outside)
    target = vault / "wiki/escape-state.md"
    target.write_text(page("Symlink State"))
    result = run(HELPER, "capture", "--vault", vault, "--cwd", caller, "--path", target, ok=False)
    assert outside.read_text() == "sentinel\\n"

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-ignore-proof-") as tmp:
    for existing in (False, True):
        for number, (rules, expected) in enumerate((
            ("/.vault-meta/\n", True),
            ("/.vault-meta\n", True),
            ("/.vault-meta/lifecycle/\n/.vault-meta/retrieval/\n", True),
            ("/.vault-meta/lifecycle/\n!/.vault-meta/lifecycle/\n"
             "/.vault-meta/lifecycle/*\n!/.vault-meta/lifecycle/.state-[0-9]*\n"
             "/.vault-meta/retrieval/\n", False),
            ("/.vault-meta/lifecycle/\n!/.vault-meta/lifecycle/\n"
             "/.vault-meta/lifecycle/*\n/.vault-meta/lifecycle/*/\n"
             "!/.vault-meta/lifecycle/.state-[0-9]*\n"
             "/.vault-meta/retrieval/\n", False),
        )):
            vault = Path(tmp).resolve() / f"vault-{existing}-{number}"
            vault.mkdir()
            subprocess.run(["git", "-C", str(vault), "init", "-q"], check=True)
            (vault / ".gitignore").write_text(rules)
            if existing:
                (vault / ".vault-meta/lifecycle").mkdir(parents=True)
                (vault / ".vault-meta/retrieval").mkdir()
            assert wiki_lifecycle._git_directory_ignored(vault, ".vault-meta/lifecycle/") == expected
            diagnostics = wiki_lifecycle.exclusion_diagnostic(vault)
            assert any("lifecycle derived-state scope" in item for item in diagnostics) != expected

with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-pending-observation-") as tmp:
    vault = Path(tmp).resolve()
    assert run(HELPER, "pending", "--vault", vault).stdout.strip() == "clean"
    assert not (vault / ".vault-meta").exists()
    life = vault / ".vault-meta/lifecycle"
    life.mkdir(parents=True)
    state_path = life / "state.json"
    for pending, retrieval, expected in (
        ({}, None, "clean"),
        ({"wiki/page.md": {"captures": {"claude:writer": {"tool": "active"}}}}, None, "pending"),
        ({}, {"owner": "claude:writer", "token": "refresh-fixture"}, "pending"),
    ):
        state = {"version": 1, "vault": str(vault), "pending": pending}
        if retrieval:
            state["retrieval"] = retrieval
        state_path.write_text(json.dumps(state))
        before = (state_path.read_bytes(), state_path.stat().st_mtime_ns)
        assert run(HELPER, "pending", "--vault", vault).stdout.strip() == expected
        assert (state_path.read_bytes(), state_path.stat().st_mtime_ns) == before
        assert sorted(p.name for p in life.iterdir()) == ["state.json"]
    state_path.write_text("[]")
    assert "incompatible" in run(HELPER, "pending", "--vault", vault, ok=False).stderr
    state_path.unlink()
    outside = vault / "outside.json"
    outside.write_text("sentinel")
    state_path.symlink_to(outside)
    assert "not a regular file" in run(HELPER, "pending", "--vault", vault, ok=False).stderr
    assert outside.read_text() == "sentinel"

# The lifecycle validator names the vault's bundle, so a nested folder called
# `wiki` never selects the lenient v0.2 rules in a v0.3 vault.
with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-bundle-version-") as tmp:
    vault = Path(tmp).resolve()
    nested = vault / "wiki/tools/wiki/p.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("---\ntype: note\nstale_after: 2026-06-30T14:00:00\n---\nBody\n")
    for version, expected in (("0.3", "stale_after"), ("0.2", None)):
        (vault / "wiki/index.md").write_text(f'---\nokf_version: "{version}"\n---\n')
        issue = wiki_lifecycle.validate(nested, MIDDLEWARE / "validate.py", vault)
        assert (issue is None) if expected is None else (issue and expected in issue), (version, issue)

# A large out-of-band batch (a script that writes hundreds of pages) is validated in process, once per page:
# the merge's results are reused by the finalize that follows. A subprocess per page, twice, took 26 s for 300
# pages, past Pi's 15 s hook deadline.
with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-large-batch-") as tmp:
    vault, _ = setup(Path(tmp))
    owner = "claude:large-batch"
    assert run(HELPER, "snapshot", "--vault", vault, "--owner", owner).stdout.strip() == "taken"
    (vault / "wiki/bulk").mkdir()
    for number in range(300):
        (vault / f"wiki/bulk/page-{number}.md").write_text(page(f"Bulk {number}"))
    module = wiki_lifecycle.validator_module(MIDDLEWARE / "validate.py")
    validated: list[str] = []
    spawned: list[object] = []
    real_validate_file, real_run = module.validate_file, subprocess.run

    def counting_validate_file(path, *args, **kwargs):
        validated.append(path)
        return real_validate_file(path, *args, **kwargs)

    def counting_run(command, *args, **kwargs):
        if any(Path(str(part)).name == "validate.py" for part in command):
            spawned.append(command)
        return real_run(command, *args, **kwargs)

    started = time.monotonic()
    with patch.object(module, "validate_file", counting_validate_file), patch.object(subprocess, "run", counting_run):
        report = wiki_lifecycle.detect(argparse.Namespace(vault=str(vault), middleware=str(MIDDLEWARE), retrieval_script=None,
                                                          owner=owner, recover_children=True))
    elapsed = time.monotonic() - started
    assert report["status"] == "synced" and "300 created" in report["summary"], report
    assert not spawned, f"validator spawned per page: {len(spawned)}"
    assert len(validated) == 300, f"each page is validated exactly once, not again by the finalize: {len(validated)}"
    if os.environ.get("OSB_LIFECYCLE_THROUGHPUT_REPORT") == "1":
        print(f"LIFECYCLE_LARGE_BATCH_SECONDS={elapsed:.9f}")
    assert (vault / "wiki/bulk/index.md").read_text().count("](./page-") == 300

# Another writer's pending work defers the merge: it keeps the snapshot and returns an empty
# validation map (never None), so the finalize that follows cannot crash on it.
with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-busy-merge-") as tmp:
    vault, _ = setup(Path(tmp))
    vault = vault.resolve()
    owner = "claude:busy-merge"
    assert run(HELPER, "snapshot", "--vault", vault, "--owner", owner).stdout.strip() == "taken"
    (vault / "wiki/shell.md").write_text(page("Shell"))
    _, state_path, _ = wiki_lifecycle.layout(vault, False)
    state = json.loads(state_path.read_text()) if state_path.exists() else {"version": 1, "vault": str(vault), "pending": {}}
    state["pending"][str(vault / "wiki/other.md")] = {"captures": {"claude:other": {"tool": "active"}}}
    state_path.write_text(json.dumps(state))
    busy_report: dict = {}
    merged = wiki_lifecycle.merge_out_of_band(vault, MIDDLEWARE, owner, lambda capture_owner: capture_owner == owner, busy_report)
    assert merged == {} and busy_report.get("busy") is True, (merged, busy_report)
    assert (vault / ".vault-meta/lifecycle" / wiki_lifecycle.snapshot_name(owner)).exists(), "busy merge keeps the snapshot"

# A plan file left in the wiki by an interrupted session (older skills allowed one) is never knowledge: a later
# session's finalize, index, log, search, catalog and read all leave it out, and nothing deletes it.
with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-left-plan-") as tmp:
    vault, caller = setup(Path(tmp))
    plan, topic = vault / "wiki/_plan.md", vault / "wiki/topic"
    capture(vault, caller, plan)
    plan.write_text(page("Plan", "Unverified zebrafish claim."))
    record(vault, caller, plan)  # interrupted here: no finalize ran
    capture(vault, caller, topic / "kept.md")
    topic.mkdir()
    (topic / "kept.md").write_text(page("Kept", "Reviewed fact."))
    record(vault, caller, topic / "kept.md")
    finalize(vault, retrieve=True)
    assert "kept" in (vault / "wiki/log.md").read_text()
    for path in vault.rglob("*"):
        if path.is_file() and path != plan and ".git" not in path.parts:
            assert "zebrafish" not in path.read_text() and "_plan" not in path.read_text(), path
    found = json.loads(run(RETRIEVE, "search", "zebrafish", "--vault", vault, "--json").stdout)
    assert not found["results"], found
    listed = json.loads(run(RETRIEVE, "catalog", "--vault", vault, "--json").stdout)
    assert listed["paths"] == ["wiki/base.md", "wiki/topic/kept.md"], listed
    run(RETRIEVE, "outline", "--vault", vault, "--page", "wiki/_plan.md", "--json", ok=False)
    assert plan.read_text() == page("Plan", "Unverified zebrafish claim.")

# Obsolete pre-ownership pending records fail closed without modifying state.
with tempfile.TemporaryDirectory(prefix="wiki-lifecycle-obsolete-capture-") as tmp:
    vault, _ = setup(Path(tmp))
    vault = vault.resolve()
    _, state_path, _ = wiki_lifecycle.layout(vault, True)
    state_path.write_text(json.dumps({"version": 1, "vault": str(vault), "pending": {str(vault / "wiki/base.md"): {"changed": True}}}))
    before = state_path.read_bytes()
    try:
        wiki_lifecycle.load_state(state_path, vault)
    except wiki_lifecycle.LifecycleError as exc:
        assert "obsolete or malformed pending capture" in str(exc)
    else:
        raise AssertionError("pre-ownership state must be refused")
    assert state_path.read_bytes() == before

print("wiki lifecycle durable-state regressions PASS")
