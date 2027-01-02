#!/usr/bin/env python3
"""`setup --configure --sync-owner obsidian-git` on a vault with external state (`external` or `none`).

Everything runs under a temporary HOME, XDG_STATE_HOME and OBSIDIAN_AGENT_CONFIG. The tests create repositories
and commit; the product must only query Git.
"""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CLI = SCRIPTS / "obsidian-second-brain.py"
BOOTSTRAP = SCRIPTS / "bootstrap-vault.py"
HOOK = ROOT / "hooks/wiki-session.sh"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source  # noqa: E402

JOURNAL = "okf-index-ownership.json"
OTHER_RECORD = b'{"schema":1,"entries":{"wiki/old/index.md":{"path":"wiki/old/index.md","before":null,"after":"0"}}}\n'
SWITCH = ("--configure", "--sync-owner", "obsidian-git")
# Runs bootstrap-vault.py and stops the process dead before its KILL_AT-th file-system change.
KILL_DRIVER = """
import os, runpy, sys
limit, count = int(os.environ["KILL_AT"]), [0]
# With FAIL_AT=n the nth retirement of a marker fails, and only the file-system changes of the rollback are counted.
fail_at, retirements = int(os.environ.get("FAIL_AT", "0")), [0]
def counted(name, function):
    def inner(*args, **kwargs):
        if name == "rename" and args[0] == "vault.json":
            retirements[0] += 1
            if retirements[0] == fail_at:
                raise OSError("induced failure")
        if retirements[0] >= fail_at:
            count[0] += 1
            if count[0] == limit:
                os._exit(99)
        return function(*args, **kwargs)
    return inner
for name in ("mkdir", "replace", "link", "rename", "unlink"):
    setattr(os, name, counted(name, getattr(os, name)))
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(script))
runpy.run_path(script, run_name="__main__")
"""
# Runs bootstrap-vault.py and stops it before it publishes the config, holding its locks, until $HELD is removed.
PAUSE_DRIVER = """
import os, runpy, sys, time
held, replace = os.environ["HELD"], os.replace
def paused(source, target, **kwargs):
    if target == "properties.json":
        open(held + ".reached", "w").close()
        while os.path.exists(held):
            time.sleep(0.05)
    return replace(source, target, **kwargs)
os.replace = paused
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(script))
runpy.run_path(script, run_name="__main__")
"""
# A sitecustomize that records each process about to wait for a lock.
LOCK_PROBE = """
import fcntl, os
_flock, waiting = fcntl.flock, os.environ.get("WAITING")
def flock(fd, operation):
    if waiting and operation == fcntl.LOCK_EX:
        open(os.path.join(waiting, str(os.getpid())), "w").close()
    return _flock(fd, operation)
fcntl.flock = flock
"""
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"
LIFECYCLE = SCRIPTS / "wiki_lifecycle.py"
READ_ONLY_GIT = {"rev-parse", "ls-files", "check-ignore", "status", "version", "--version", "diff", "show", "cat-file",
                 "ls-tree", "log"}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.vault = self.root / "vault"
        self.config = self.root / "cfg" / "properties.json"
        self.env = {**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(self.root / "state"),
                    "OBSIDIAN_AGENT_CONFIG": str(self.config), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@example.invalid", "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("OBSIDIAN_VAULT_PATH", "OBSIDIAN_AGENT_PROFILE", "XDG_CONFIG_HOME"):
            self.env.pop(name, None)
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bootstrap = load_source("osb_owner_switch_bootstrap", str(BOOTSTRAP))
        self.layout = self.bootstrap.state_layout

    # -- helpers -------------------------------------------------------------
    def run_process(self, argv, **kwargs):
        return subprocess.run([str(item) for item in argv], env=self.env, text=True, capture_output=True,
                              cwd=self.root, **{"stdin": subprocess.DEVNULL, **kwargs})

    def git(self, *args):
        result = self.run_process(["git", "-C", self.vault, *args])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def cli(self, *args):
        result = self.run_process([sys.executable, CLI, "setup", "--vault", self.vault, *args, "--json"])
        return result, json.loads(result.stdout)

    def preview(self, *args):
        result, output = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output

    def apply(self, *args):
        output = self.preview(*args)
        result, applied = self.cli(*args, "--apply", "--confirm", output["planHash"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return applied

    def refused(self, code, *args):
        before = self.contents()
        result, output = self.cli(*(args or SWITCH))
        self.assertEqual((result.returncode, output.get("code")), (1, code), result.stdout + result.stderr)
        self.assertEqual(self.contents(), before)
        return output["error"]

    def contents(self):
        """Every file that matters: the vault (with .git's ownership record), the config and the state."""
        found = {}
        for path in sorted(self.root.rglob("*")):
            relative = path.relative_to(self.root)
            if ".git" in relative.parts and path.name != JOURNAL:
                continue
            if path.is_file() and not path.is_symlink() and not path.name.endswith((".lock", ".tmp")):
                found[relative.as_posix()] = path.read_bytes()
        return found

    def install_plugin(self):
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "manifest.json").write_text('{"id":"obsidian-git","version":"2.39.0"}')
        (self.vault / ".obsidian/community-plugins.json").write_text('["obsidian-git"]')

    def start_external(self, owner="external", git=True, write=True):
        """A vault set up with an external owner, with one page written through the hook."""
        self.vault.mkdir(parents=True, exist_ok=True)
        if git:
            self.git("init", "-q")
        self.install_plugin()
        self.apply("--configure", "--sync-owner", owner)
        self.apply("--sync-owner", owner)  # scaffold the wiki
        if write:
            self.hook_write("first")

    def state(self, vault=None) -> Path:
        return self.layout.external_root(vault or self.vault)

    def config_value(self):
        return json.loads(self.config.read_text())

    def hook(self, command, event):
        return self.run_process(["bash", HOOK, command], input=json.dumps(event), stdin=None)

    def write_event(self, page):
        content = f"---\ntype: note\n---\n\n# {page.stem}\n\nMarker {page.stem}.\n"
        return content, {"session_id": page.stem, "tool_use_id": "t1", "tool_name": "Write",
                         "tool_input": {"file_path": str(page), "content": content}}

    def hook_write(self, name):
        page = self.vault / f"wiki/{name}.md"
        content, event = self.write_event(page)
        prewrite = self.hook("prewrite", event)
        self.assertEqual((prewrite.returncode, "deny" in prewrite.stdout), (0, False), prewrite.stdout + prewrite.stderr)
        page.write_text(content)
        self.assertEqual(self.hook("postwrite", event).returncode, 0)
        stop = self.hook("stop", {"session_id": name})
        self.assertEqual((stop.returncode, stop.stdout.strip()), (0, "synced"), stop.stdout + stop.stderr)
        self.assertIn(f"(./{name}.md)", (self.vault / "wiki/index.md").read_text())

    def denial(self):
        prewrite = self.hook("prewrite", self.write_event(self.vault / "wiki/denied.md")[1])
        self.assertEqual(prewrite.returncode, 0, prewrite.stderr)
        if not prewrite.stdout.strip():
            return None
        return json.loads(prewrite.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def assert_switched(self, *pages, doctor_status="ok"):
        """The end state of a switch: an ordinary obsidian-git vault."""
        self.assertEqual(self.config_value()["sync"]["owner"], "obsidian-git")
        self.assertFalse((self.state() / "vault.json").exists())
        self.assertFalse((self.state() / JOURNAL).exists(), "the state copy is retired, so no later switch restores it")
        self.assertFalse(self.layout.resolve(self.vault).external)
        ignore = (self.vault / ".gitignore").read_text()
        for line in ("/.vault-meta/retrieval/", "/.vault-meta/lifecycle/", "/.vault-meta/okf-index-ownership.json"):
            self.assertIn(line, ignore)
        self.assertTrue((self.vault / ".obsidian/plugins/obsidian-git/data.json").is_file())
        self.bootstrap.owner_switch.verify_exclusions(self.vault)
        doctor = json.loads(self.run_process([sys.executable, CLI, "doctor", "--vault", self.vault, "--json"]).stdout)
        workflow = next(stage for stage in doctor["readiness"]["stages"] if stage["name"] == "workflow")
        self.assertEqual((workflow["status"], workflow["syncOwner"]), (doctor_status, "obsidian-git"), workflow)
        if doctor_status == "ok":
            exclusions = doctor["readiness"]["diagnostics"]["cacheExclusions"]
            self.assertTrue(exclusions["effective"] and not exclusions["tracked"], exclusions)
        for name in pages:
            self.assertIn(f"(./{name}.md)", (self.vault / "wiki/index.md").read_text())


class SwitchTests(Base):
    def check_switch(self, owner):
        self.start_external(owner)
        record = (self.state() / JOURNAL).read_bytes()
        history = sorted(path.name for path in (self.state() / "lifecycle").rglob("*") if path.is_file())
        before = self.contents()
        output = self.preview(*SWITCH)
        self.assertEqual(self.contents(), before, "the preview writes nothing")
        plan = output["plan"]
        switch = plan["switch"]
        destination = self.vault / ".git" / JOURNAL
        self.assertEqual((switch["from"], switch["to"], switch["ownershipRecord"]["action"]), (owner, "obsidian-git", "copy"))
        self.assertEqual(switch["ownershipRecord"]["destination"]["path"], str(destination))
        self.assertIn("wiki/index.md", switch["ownershipRecord"]["source"]["entries"])
        self.assertEqual(switch["retire"], [str(self.state() / JOURNAL), str(self.state() / "vault.json")])
        self.assertIn("lifecycle", switch["kept"])
        self.assertIn(" build --vault ", switch["searchIndex"])
        self.assertIn("synced folder", switch["warnings"][0])
        self.assertEqual(plan["configDifferences"]["sync.owner"], {"from": owner, "to": "obsidian-git"})
        self.assertEqual(plan["writes"][0]["path"], str(self.config), "the config is published first")
        self.assertEqual({Path(item["path"]).name for item in plan["writes"]},
                         {"properties.json", ".gitignore", "data.json", JOURNAL})
        text = self.run_process([sys.executable, CLI, "setup", "--vault", self.vault, *SWITCH]).stdout
        for expected in (f"Sync owner: {owner} -> obsidian-git", "Ownership record action: copy", "Retire (rename aside): ",
                         "rebuild the search index with: ", "Warning: ", f"--apply --confirm {output['planHash']}"):
            self.assertIn(expected, text)
        head = self.run_process(["git", "-C", self.vault, "rev-parse", "--verify", "-q", "HEAD"]).returncode
        index = self.git("ls-files", "--stage")

        self.apply(*SWITCH)

        self.assertEqual(destination.read_bytes(), record)
        self.assertEqual(self.run_process(["git", "-C", self.vault, "rev-parse", "--verify", "-q", "HEAD"]).returncode, head)
        self.assertEqual(self.git("ls-files", "--stage"), index)
        after = sorted(path.name for path in (self.state() / "lifecycle").rglob("*") if path.is_file())
        self.assertEqual(after, sorted([*history, "writer.lock"]),
                         "nothing else in the state directory is deleted; only the switch's own batch lock is new")
        self.assert_switched("first")
        self.hook_write("second")
        self.assert_switched("first", "second")
        # The search index is rebuilt where obsidian-git keeps it, with the command the preview printed.
        built = self.run_process(["bash", "-c", switch["searchIndex"].partition("with: ")[2]])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        found = json.loads(self.run_process([sys.executable, CLI, "search", "second", "--vault", self.vault, "--json"]).stdout)
        self.assertEqual(found["index"], str(self.vault / ".vault-meta/retrieval/bm25.json"))
        self.assertEqual(found["results"][0]["path"], "wiki/second.md")
        # A rerun has nothing left to switch.
        again = self.preview(*SWITCH)["plan"]
        self.assertEqual((again["writes"], "switch" in again), ([], False))

    def test_switch_from_external(self):
        self.check_switch("external")

    def test_switch_from_none(self):
        self.check_switch("none")

    def test_round_trip_through_every_mode(self):
        self.vault.mkdir()
        self.git("init", "-q")
        self.install_plugin()
        self.apply(*SWITCH)
        self.apply("--sync-owner", "obsidian-git")
        self.hook_write("one")
        self.git("add", "-A")
        self.git("commit", "-qm", "one")
        pages = ["one"]
        for owner, name in (("external", "two"), ("obsidian-git", "three"), ("none", "four"), ("obsidian-git", "five")):
            if owner == "obsidian-git":  # the vault's record is the one from before the pages written outside it
                self.assertIn("--replace-ownership-record", self.refused("ownership-journal-conflict"))
                self.apply(*SWITCH, "--replace-ownership-record")
            else:
                self.apply("--configure", "--sync-owner", owner)
            pages.append(name)
            self.hook_write(name)
            for page in pages:
                self.assertIn(f"(./{page}.md)", (self.vault / "wiki/index.md").read_text(), owner)
        self.assert_switched(*pages)

    def test_a_vault_in_a_subdirectory_of_a_repository_and_a_crlf_gitignore(self):
        outer = self.root / "repo"
        outer.mkdir()
        self.vault = outer
        self.git("init", "-q")
        self.vault = outer / "notes"
        self.start_external(git=False)
        (self.vault / ".gitignore").write_bytes(b"keep\r\n")
        plan = self.preview(*SWITCH)["plan"]
        self.assertEqual(plan["switch"]["ownershipRecord"]["destination"]["path"], str(self.vault / ".vault-meta" / JOURNAL))
        warning = "doctor will report the workflow as blocked with vault-not-git-worktree"
        self.assertIn(warning, " ".join(plan["switch"]["warnings"]))
        self.apply(*SWITCH)
        ignore = (self.vault / ".gitignore").read_bytes()
        self.assertTrue(ignore.startswith(b"keep\r\n"))
        self.assertNotIn(b"\n", ignore.replace(b"\r\n", b""))
        # Doctor reports a vault below a repository root as it does for any obsidian-git vault there.
        self.assert_switched("first", doctor_status="blocked")
        self.hook_write("second")

    def test_a_linked_worktree(self):
        main = self.root / "main"
        main.mkdir()
        self.vault = main
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("worktree", "add", "-q", str(self.root / "vault"))
        self.vault = self.root / "vault"
        self.start_external(git=False)
        self.assertNotIn("vault-not-git-worktree", " ".join(self.preview(*SWITCH)["plan"]["switch"]["warnings"]))
        self.apply(*SWITCH)
        self.assertTrue((main / ".git/worktrees/vault" / JOURNAL).is_file())
        self.assert_switched("first")
        self.hook_write("second")

    def test_other_profiles_that_select_the_vault_are_warned_about(self):
        self.start_external()
        base = self.home / ".config/obsidian-second-brain"
        (base / "profiles").mkdir(parents=True)
        value = {"vaultPath": str(self.vault), "sync": {"owner": "none"}}
        (base / "profiles/work.json").write_text(json.dumps(value))
        (base / "profiles/elsewhere.json").write_text(json.dumps({**value, "vaultPath": str(self.root / "other")}))
        (base / "properties.json").write_text(json.dumps({**value, "sync": {"owner": "external"}}))
        warnings = self.preview(*SWITCH)["plan"]["switch"]["warnings"][1:]
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn('properties.json also selects this vault with sync.owner "external"', warnings[0])
        self.assertIn('work.json also selects this vault with sync.owner "none"', warnings[1])

    def test_a_profile_selects_the_config_that_is_switched(self):
        del self.env["OBSIDIAN_AGENT_CONFIG"], os.environ["OBSIDIAN_AGENT_CONFIG"]
        self.vault.mkdir()
        self.git("init", "-q")
        self.install_plugin()
        self.apply("--profile", "work", "--configure", "--sync-owner", "external")
        output = self.preview("--profile", "work", *SWITCH)
        self.assertIn("--profile work", output["plan"]["switch"]["searchIndex"].replace("OBSIDIAN_AGENT_PROFILE=", "--profile "))
        self.apply("--profile", "work", *SWITCH)
        config = self.home / ".config/obsidian-second-brain/profiles/work.json"
        self.assertEqual(json.loads(config.read_text())["sync"]["owner"], "obsidian-git")
        self.assertFalse((self.state() / "vault.json").exists())

    def test_only_read_only_git_commands_run(self):
        self.start_external()
        real, log, shim = shutil.which("git"), self.root / "git.log", self.root / "shim"
        shim.mkdir()
        (shim / "git").write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{log}"\nexec "{real}" "$@"\n')
        (shim / "git").chmod(0o755)
        self.env["PATH"] = f"{shim}{os.pathsep}{self.env['PATH']}"
        self.apply(*SWITCH)
        commands = []
        for line in log.read_text().splitlines():
            words = line.split()
            while words[0] in ("-C", "-c"):
                words = words[2:]
            while words[0].startswith("--") and words[0] != "--version":
                words = words[1:]
            commands.append(words[0])
        self.assertTrue(commands)
        self.assertEqual(set(commands) - READ_ONLY_GIT, set(), log.read_text())


class ConcurrentWriteTests(Base):
    """Writers that chose their state folder before the switch and got its lock only after it."""

    def during_a_switch(self, waiters):
        """Start ``{name: (argv, stdin)}`` while a switch holds its locks; return their results once it is done."""
        held, waiting, probe = self.root / "held", self.root / "waiting", self.root / "probe"
        for folder in (waiting, probe):
            folder.mkdir()
        (probe / "sitecustomize.py").write_text(LOCK_PROBE)
        (self.root / "pause.py").write_text(PAUSE_DRIVER)
        held.write_text("")
        plan_hash = self.preview(*SWITCH)["planHash"]
        switch = subprocess.Popen(
            [sys.executable, str(self.root / "pause.py"), str(BOOTSTRAP), "--vault", str(self.vault), *SWITCH,
             "--apply", "--confirm", plan_hash], env={**self.env, "HELD": str(held)}, cwd=self.root,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        started = {}
        try:
            self.wait_for(lambda: Path(f"{held}.reached").exists() or switch.poll() is not None)
            self.assertIsNone(switch.poll(), "the switch ended before it could be paused")
            environment = {**self.env, "PYTHONPATH": str(probe), "WAITING": str(waiting)}
            for name, (argv, text) in waiters.items():
                process = subprocess.Popen([str(item) for item in argv], env=environment, cwd=self.root, text=True,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                process.stdin.write(text or "")
                process.stdin.close()
                process.stdin = None
                started[name] = process
            self.wait_for(lambda: len(list(waiting.iterdir())) >= len(waiters))
            time.sleep(0.5)
        finally:
            held.unlink()
        output = switch.communicate(timeout=60)
        self.assertEqual(switch.returncode, 0, output)
        results = {}
        for name, process in started.items():
            stdout, stderr = process.communicate(timeout=60)
            results[name] = (process.returncode, stdout, stderr)
        return results

    def wait_for(self, condition):
        deadline = time.monotonic() + 45
        while not condition():
            self.assertLess(time.monotonic(), deadline, "nothing reached the lock")
            time.sleep(0.05)

    def lifecycle_files(self):
        life = self.state() / "lifecycle"
        return {path.name: path.read_bytes() for path in life.rglob("*")
                if path.is_file() and not path.name.endswith(".lock")}

    def prewrite(self):
        return ([shutil.which("bash"), HOOK, "prewrite"],
                json.dumps(self.write_event(self.vault / "wiki/late.md")[1]))

    def assert_denied(self, result):
        code, stdout, stderr = result
        self.assertEqual(code, 0, stderr)
        self.assertTrue(stdout.strip(), "the write was allowed, into the retired state folder")
        reason = json.loads(stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("changed while this command waited", reason)

    def test_writes_waiting_during_the_switch_are_refused(self):
        self.start_external()
        page = self.vault / "wiki/first.md"
        before = self.lifecycle_files()
        base = [sys.executable, LIFECYCLE]
        batch = load_source("osb_owner_switch_batch", str(SCRIPTS / "wiki_batch.py"))
        bundle = {"version": 1, "operations": [{"path": "wiki/batched.md", "expectedHash": None,
                                                "content": "---\ntype: note\n---\n\n# Batched\n"}]}
        plan_hash = batch.inspect(self.vault, bundle, self.config)["planHash"]
        apply_batch = ("import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); import wiki_batch\n"
                       "wiki_batch.apply(pathlib.Path(sys.argv[2]), json.loads(sys.argv[3]), "
                       "pathlib.Path(sys.argv[4]), sys.argv[5])")
        results = self.during_a_switch({
            "prewrite": self.prewrite(),
            "record": ([*base, "record", "--vault", self.vault, "--cwd", self.vault, "--path", page,
                        "--validator", MIDDLEWARE / "validate.py"], None),
            "snapshot": ([*base, "snapshot", "--vault", self.vault, "--owner", "claude:late"], None),
            "stop": ([shutil.which("bash"), HOOK, "stop"], json.dumps({"session_id": "first"})),
            "sync": ([sys.executable, MIDDLEWARE / "sync.py", self.vault], None),
            "batch": ([sys.executable, "-c", apply_batch, SCRIPTS, self.vault, json.dumps(bundle), self.config,
                       plan_hash], None),
        })
        self.assert_denied(results["prewrite"])
        for name in ("record", "snapshot"):
            code, _, stderr = results[name]
            self.assertEqual(code, 1, name)
            self.assertIn("changed while this command waited", stderr, name)
        self.assertIn("changed while this command waited", results["stop"][1], results["stop"])
        self.assertNotEqual(results["sync"][0], 0, results["sync"])
        self.assertIn("changed while this command waited", results["sync"][1] + results["sync"][2])
        self.assertNotEqual(results["batch"][0], 0, results["batch"])
        self.assertIn("changed while this command waited", results["batch"][2])
        self.assertFalse((self.vault / "wiki/batched.md").exists())
        self.assertEqual(self.lifecycle_files(), before, "nothing was written to the retired folder")
        self.assert_switched("first")
        self.hook_write("after")

    def test_a_write_is_refused_when_no_lifecycle_folder_existed_yet(self):
        self.start_external(write=False)
        self.assertFalse((self.state() / "lifecycle").exists())
        results = self.during_a_switch({"prewrite": self.prewrite()})
        self.assert_denied(results["prewrite"])
        self.assertEqual(self.lifecycle_files(), {})
        self.assertFalse((self.vault / ".vault-meta/lifecycle").exists())


class RecordTests(Base):
    def restore(self, error):
        """Run the command the refusal prints."""
        command = re.search(r"`(mv [^`]+)`", error).group(1)
        subprocess.run(shlex.split(command), check=True)

    def test_what_replaces_the_state_is_synced_to_disk_before_it_is_retired(self):
        self.destination.write_bytes(OTHER_RECORD)
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git",
                                       replace_record=True)
        synced, at_retirement = set(), []
        real_fsync, real_retire = os.fsync, self.bootstrap._retire

        def fsync(fd):
            synced.add(os.fstat(fd).st_ino)
            real_fsync(fd)

        def retire(*args):
            at_retirement.append(set(synced))
            real_retire(*args)

        with mock.patch.object(os, "fsync", fsync), mock.patch.object(self.bootstrap, "_retire", retire):
            self.bootstrap.apply_plan(plan)
        backup = next(self.state().glob("okf-index-ownership.replaced-*.json"))
        published = [self.config, self.destination, backup]
        missing = [str(path) for path in [*published, *(path.parent for path in published)]
                   if path.stat().st_ino not in at_retirement[0]]
        self.assertEqual(missing, [])

    def test_a_half_saved_record_is_not_taken_for_no_record(self):
        saved = f".{JOURNAL}.0123.old"
        (self.state() / JOURNAL).rename(self.state() / saved)
        error = self.refused("ownership-record-interrupted", *SWITCH)
        self.assertIn(str(self.state() / saved), error)
        self.restore(error)
        (self.vault / ".git" / saved).write_bytes(OTHER_RECORD)
        error = self.refused("ownership-record-interrupted", *SWITCH)
        self.assertIn(str(self.vault / ".git" / saved), error)
        self.restore(error)
        self.refused("ownership-journal-conflict", *SWITCH)
        self.apply(*SWITCH, "--replace-ownership-record")
        self.assertEqual(self.destination.read_bytes(), self.record)
        self.assert_switched("first")

    def test_a_half_saved_record_is_found_when_the_config_already_means_obsidian_git(self):
        self.destination.write_bytes(OTHER_RECORD)
        saved = f".{JOURNAL}.0123.old"
        (self.state() / JOURNAL).rename(self.state() / saved)
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}))
        error = self.refused("ownership-record-interrupted", *SWITCH)
        self.assertIn(str(self.state() / saved), error)

    def test_another_config_that_disagrees_does_not_block_the_one_named_by_config(self):
        """The ownership lock sees only the default selection; a disagreement there is not a switch."""
        work = self.root / "work.json"
        self.config.rename(work)
        for other in (json.dumps({"vaultPath": str(self.vault)}), "{bad"):
            with self.subTest(other):
                self.config.write_text(other)
                (self.state() / JOURNAL).unlink(missing_ok=True)
                command = [sys.executable, CLI, "index-adopt", "--config", work, "--json", "wiki/index.md"]
                result = self.run_process(command)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                plan_hash = json.loads(result.stdout)["planHash"]
                result = self.run_process([*command, "--apply", "--confirm", plan_hash])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("wiki/index.md", (self.state() / JOURNAL).read_text())

    def test_a_half_saved_record_at_the_old_path_of_a_moved_vault_refuses(self):
        old_state = self.state()
        self.vault = self.root / "moved"
        (self.root / "vault").rename(self.vault)
        (old_state / JOURNAL).rename(old_state / f".{JOURNAL}.0123.old")
        error = self.refused("ownership-record-interrupted", *SWITCH, "--moved-from", str(self.root / "vault"))
        self.restore(error)
        self.apply(*SWITCH, "--moved-from", str(self.root / "vault"))
        self.assert_switched("first")

    def setUp(self):
        super().setUp()
        self.start_external()
        self.destination = self.vault / ".git" / JOURNAL
        self.record = (self.state() / JOURNAL).read_bytes()

    def test_a_different_record_in_the_vault_is_refused_until_replaced_with_a_backup(self):
        self.destination.write_bytes(OTHER_RECORD)
        message = self.refused("ownership-journal-conflict")
        for expected in (str(self.destination), str(self.state() / JOURNAL), "wiki/old/index.md", "wiki/index.md",
                         "--replace-ownership-record"):
            self.assertIn(expected, message)
        output = self.preview(*SWITCH, "--replace-ownership-record")
        shown = output["plan"]["switch"]["ownershipRecord"]
        backup = Path(shown["backup"])
        self.assertEqual((shown["action"], backup.parent), ("replace", self.state()))
        text = self.run_process([sys.executable, CLI, "setup", "--vault", self.vault, *SWITCH, "--replace-ownership-record"]).stdout
        self.assertIn(f"backup: {backup}", text)
        self.assertIn("--replace-ownership-record --apply --confirm", text)
        # The preview's confirmation does not cover the command without the flag, or a changed record.
        result, error = self.cli(*SWITCH, "--apply", "--confirm", output["planHash"])
        self.assertEqual((result.returncode, error["code"]), (1, "ownership-journal-conflict"))
        self.destination.write_bytes(OTHER_RECORD + b"\n")
        self.refused("stale-plan", *SWITCH, "--replace-ownership-record", "--apply", "--confirm", output["planHash"])
        self.destination.write_bytes(OTHER_RECORD)
        self.apply(*SWITCH, "--replace-ownership-record")
        self.assertEqual((self.destination.read_bytes(), backup.read_bytes()), (self.record, OTHER_RECORD))
        self.assert_switched("first")

    def test_an_identical_record_needs_no_flag_and_the_flag_is_refused(self):
        self.destination.write_bytes(self.record)
        self.refused("ownership-replace-not-applicable", *SWITCH, "--replace-ownership-record")
        self.assertEqual(self.preview(*SWITCH)["plan"]["switch"]["ownershipRecord"]["action"], "identical")
        self.apply(*SWITCH)
        self.assert_switched("first")
        self.refused("ownership-replace-not-applicable", *SWITCH, "--replace-ownership-record")

    def test_a_record_left_in_the_vault_is_not_used_by_a_later_external_switch(self):
        self.apply(*SWITCH)
        self.hook_write("second")
        current = self.destination.read_bytes()
        self.apply("--configure", "--sync-owner", "external")
        self.assertEqual((self.state() / JOURNAL).read_bytes(), current)

    def test_anything_reviewed_that_changes_refuses(self):
        changes = {
            "marker": lambda: (self.state() / "vault.json").write_text(
                (self.state() / "vault.json").read_text().replace("external", "none")),
            "state record": lambda: (self.state() / JOURNAL).write_bytes(OTHER_RECORD),
            "config": lambda: self.config.write_text(json.dumps({**self.config_value(), "extra": 1})),
            "gitignore": lambda: (self.vault / ".gitignore").write_text("later\n"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                output = self.preview(*SWITCH)
                saved = self.contents()
                change()
                self.refused("stale-plan", *SWITCH, "--apply", "--confirm", output["planHash"])
                for relative, data in saved.items():
                    (self.root / relative).write_bytes(data)
                (self.vault / ".gitignore").unlink(missing_ok=True)


class InterruptionTests(Base):
    def assert_refused_or_complete(self, record, refused):
        """After a kill: a hook write is refused, or one owner's layout is complete with the ownership record."""
        if self.config_value()["vaultPath"] != str(self.vault):
            return  # a moved vault the config does not name yet: the hook does not govern it
        # An allowed prewrite leaves a capture behind, so put the lifecycle folders back as the kill left them.
        # Only those: copying the whole tree would split the two names a killed rollback can leave on one file.
        kept = self.root.parent / f"{self.root.name}.killed"
        folders = [*(root / "lifecycle" for root in self.root.glob("state/obsidian-second-brain/vaults/*")),
                   self.vault / ".vault-meta/lifecycle"]
        saved = [(folder, kept / str(number)) for number, folder in enumerate(folders)]
        for folder, copy in saved:
            if folder.exists():
                shutil.copytree(folder, copy)
        reason = self.denial()
        for folder, copy in saved:
            shutil.rmtree(folder, ignore_errors=True)
            if copy.exists():
                shutil.copytree(copy, folder)
        shutil.rmtree(kept, ignore_errors=True)
        if reason is not None:
            refused.append(reason)
        elif self.config_value()["sync"]["owner"] == "external":
            self.assertEqual(json.loads((self.state() / "vault.json").read_text())["syncOwner"], "external")
            self.assertEqual((self.state() / JOURNAL).read_bytes(), record)
        else:
            self.assertFalse((self.state() / "vault.json").exists())
            self.assertEqual((self.vault / ".git" / JOURNAL).read_bytes(), record)

    def kill_at_every_step(self, args, fail_at=0):
        """Stop the switch (or, with ``fail_at``, its rollback) before each file-system change in turn, then rerun it."""
        old = self.state(self.root / "vault") / JOURNAL
        record = (old if old.exists() else self.state() / JOURNAL).read_bytes()
        saved = self.root.parent / f"{self.root.name}.saved"
        self.addCleanup(shutil.rmtree, saved, True)
        shutil.copytree(self.root, saved, symlinks=True)
        driver = self.root.parent / f"{self.root.name}.driver.py"
        driver.write_text(KILL_DRIVER)
        self.addCleanup(driver.unlink)
        initial_config, initial = self.config.read_bytes(), self.contents()
        refused = []
        for step in range(1, 60):
            plan_hash = self.preview(*args)["planHash"]
            self.env.update(KILL_AT=str(step), FAIL_AT=str(fail_at))
            result = self.run_process([sys.executable, driver, BOOTSTRAP, "--vault", self.vault, *args,
                                       "--apply", "--confirm", plan_hash])
            del self.env["KILL_AT"], self.env["FAIL_AT"]
            if result.returncode == (1 if fail_at else 0):
                if fail_at:
                    self.assertIn("induced failure", result.stdout + result.stderr)
                    self.assertEqual(self.contents(), initial)
                return step, refused
            self.assertEqual(result.returncode, 99, result.stdout + result.stderr)
            with self.subTest(step=step):
                before = len(refused)
                self.assert_refused_or_complete(record, refused)
                if not fail_at and self.config.read_bytes() != initial_config:
                    self.assertGreater(len(refused), before, "writes are allowed although the switch is unfinished")
                self.apply(*args)
                self.assert_switched("first")
                self.hook_write("after")
            shutil.rmtree(self.root)
            shutil.copytree(saved, self.root, symlinks=True)
        self.fail("the switch never completed")

    def test_a_kill_at_every_step_is_completed_by_running_setup_again(self):
        self.start_external()
        (self.vault / ".git" / JOURNAL).write_bytes(OTHER_RECORD)
        steps, refused = self.kill_at_every_step((*SWITCH, "--replace-ownership-record"))
        self.assertGreaterEqual(steps, 7, "config, .gitignore, profile, backup, record, record and marker retirement")
        self.assertTrue(refused)
        for reason in refused:
            self.assertIn("state-layout-unexpected", reason)
            self.assertIn("--configure --sync-owner obsidian-git", reason)
            self.assertIn("completes the switch back", reason)

    def test_a_kill_while_switching_a_moved_vault(self):
        self.start_external()
        moved = self.root / "moved"
        self.vault.rename(moved)
        self.vault = moved
        steps, refused = self.kill_at_every_step((*SWITCH, "--moved-from", str(self.root / "vault")))
        self.assertGreaterEqual(steps, 8)
        self.assertTrue(refused)

    def move_and_name_the_new_path(self):
        old, self.vault = self.vault, self.root / "moved"
        old.rename(self.vault)
        self.config.write_text(json.dumps({**self.config_value(), "vaultPath": str(self.vault)}))
        return old

    def test_a_kill_while_switching_a_moved_vault_the_config_already_names(self):
        self.start_external()
        old = self.move_and_name_the_new_path()
        steps, refused = self.kill_at_every_step((*SWITCH, "--moved-from", str(old)))
        self.assertGreaterEqual(steps, 8)
        self.assertTrue(refused)

    def test_a_kill_during_the_rollback_of_a_switch(self):
        self.start_external()
        steps, refused = self.kill_at_every_step(SWITCH, fail_at=1)
        self.assertGreaterEqual(steps, 6)
        self.assertTrue(refused)

    def test_a_kill_during_the_rollback_of_a_moved_vault(self):
        self.start_external()
        old = self.move_and_name_the_new_path()
        steps, refused = self.kill_at_every_step((*SWITCH, "--moved-from", str(old)), fail_at=2)
        self.assertGreaterEqual(steps, 8)
        self.assertTrue(refused)

    def test_a_write_between_the_move_of_the_state_and_its_retirement_can_be_resolved(self):
        self.start_external()
        old = self.move_and_name_the_new_path()
        # As a kill leaves it: the new path has its record and marker, and the old two are not retired yet.
        record = (self.state(old) / JOURNAL).read_bytes()
        self.layout.create_external(self.vault, "external")
        (self.state() / JOURNAL).write_bytes(record)
        self.hook_write("window")
        error = self.refused("moved-state-conflict", *SWITCH, "--moved-from", str(old))
        command = re.search(r"`(mv [^`]+)`", error).group(1)
        subprocess.run(shlex.split(command), check=True)
        self.apply(*SWITCH, "--moved-from", str(old))
        self.assert_switched("first", "window")

    def test_the_doctor_names_the_command_that_completes_an_interrupted_switch(self):
        self.start_external()
        self.config.write_text(json.dumps({**self.config_value(), "sync": {"owner": "obsidian-git"}}))
        doctor = json.loads(self.run_process([sys.executable, CLI, "doctor", "--vault", self.vault, "--json"]).stdout)
        action = next(item for item in doctor["readiness"]["nextActions"] if item["code"] == "complete-owner-switch")
        self.assertEqual(action["argv"][-4:], [str(self.vault), "--configure", "--sync-owner", "obsidian-git"])
        self.apply(*SWITCH)
        self.assert_switched("first")

    def test_an_ordinary_failure_rolls_everything_back(self):
        self.start_external()
        (self.vault / ".git" / JOURNAL).write_bytes(OTHER_RECORD)
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git",
                                       replace_record=True)
        before = self.contents()
        real = os.rename

        def fail_on_marker(source, target, **kwargs):
            if source == "vault.json":
                raise OSError("disk full")
            return real(source, target, **kwargs)

        for patch in (mock.patch.object(os, "rename", fail_on_marker),
                      mock.patch.object(self.bootstrap.owner_switch, "verify_exclusions", side_effect=OSError("no"))):
            with patch, self.assertRaises(OSError):
                self.bootstrap.apply_plan(plan)
            self.assertEqual(self.contents(), before)
        self.assertIsNone(self.denial())

    def retired_names(self):
        """``{state file name: the name a switch renames it to}``."""
        return {name: f"{Path(name).stem}.retired-{hashlib.sha256((self.state() / name).read_bytes()).hexdigest()[:12]}.json"
                for name in (JOURNAL, "vault.json")}

    def test_a_state_file_with_two_names_is_retired_completely(self):
        """A rollback killed between its link and its unlink leaves this, and renaming one onto the other does nothing."""
        self.start_external()
        names = self.retired_names()
        for name, retired in names.items():
            os.link(self.state() / name, self.state() / retired)
        self.apply(*SWITCH)
        self.assertEqual([name for name in names if (self.state() / name).exists()], [])
        self.assert_switched("first")

    def test_a_retired_file_with_other_content_is_not_replaced(self):
        self.start_external()
        other = self.state() / self.retired_names()["vault.json"]
        other.write_text("someone else's\n")
        before = self.contents()
        result, output = self.cli(*SWITCH, "--apply", "--confirm", self.preview(*SWITCH)["planHash"])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("holds other content", output["error"])
        self.assertEqual(other.read_text(), "someone else's\n")
        self.assertEqual(self.contents(), before)
        self.assertIsNone(self.denial())

    def test_rollback_accepts_a_state_file_that_is_already_back(self):
        self.start_external()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git")
        names, before, real = self.retired_names(), self.contents(), os.rename

        def put_back_then_fail(source, target, **kwargs):
            if source == "vault.json":
                os.link(self.state() / names[JOURNAL], self.state() / JOURNAL)
                raise OSError("disk full")
            return real(source, target, **kwargs)

        with mock.patch.object(os, "rename", put_back_then_fail), self.assertRaisesRegex(OSError, "disk full"):
            self.bootstrap.apply_plan(plan)
        self.assertEqual(self.contents(), before)

    def test_rollback_never_undoes_a_concurrent_edit(self):
        self.start_external()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git")

        def edit_then_fail(vault):
            (self.vault / ".gitignore").write_text("edited meanwhile\n")
            raise OSError("no")

        with mock.patch.object(self.bootstrap.owner_switch, "verify_exclusions", edit_then_fail):
            with self.assertRaisesRegex(ValueError, "rollback left"):
                self.bootstrap.apply_plan(plan)
        self.assertEqual((self.vault / ".gitignore").read_text(), "edited meanwhile\n")
        self.assertEqual(self.config_value()["sync"]["owner"], "external")
        self.assertTrue((self.state() / "vault.json").is_file())


class MovedVaultTests(Base):
    def setUp(self):
        super().setUp()
        self.start_external()
        self.old = self.vault
        self.record = (self.state() / JOURNAL).read_bytes()

    def move(self, name="moved"):
        self.vault = self.root / name
        self.old.rename(self.vault)

    def test_the_old_path_comes_from_the_config(self):
        self.move()
        old_state = self.state(self.old)
        switch = self.preview(*SWITCH)["plan"]["switch"]
        self.assertEqual((switch["movedFrom"], switch["from"], switch["ownershipRecord"]["source"]["path"]),
                         (str(self.old), "external", str(old_state / JOURNAL)))
        self.apply(*SWITCH)
        self.assertEqual((self.vault / ".git" / JOURNAL).read_bytes(), self.record)
        self.assertEqual(self.config_value()["vaultPath"], str(self.vault))
        self.assertEqual([old_state / name for name in (JOURNAL, "vault.json") if (old_state / name).exists()], [])
        self.assertTrue((old_state / "lifecycle").is_dir())
        self.assert_switched("first")
        self.hook_write("second")

    def test_moved_from_names_the_old_path_once_the_config_was_updated(self):
        self.move()
        self.config.write_text(json.dumps({**self.config_value(), "vaultPath": str(self.vault)}))
        self.assertIn("state-layout-missing", self.denial())
        self.apply(*SWITCH, "--moved-from", str(self.old))
        self.assertEqual((self.vault / ".git" / JOURNAL).read_bytes(), self.record)
        self.assert_switched("first")

    def test_a_copy_is_not_a_move(self):
        self.vault = self.root / "copy"
        shutil.copytree(self.old, self.vault)
        self.config.write_text(json.dumps({**self.config_value(), "vaultPath": str(self.vault)}))
        self.refused("moved-from-still-exists", *SWITCH, "--moved-from", str(self.old))

    def test_a_marker_for_another_path_a_missing_one_and_a_disagreeing_new_state_refuse(self):
        self.move()
        self.refused("moved-from-no-state", *SWITCH, "--moved-from", str(self.root / "never"))
        self.refused("moved-from-invalid", *SWITCH, "--moved-from", str(self.vault))
        self.layout.create_external(self.vault, "none")
        self.refused("moved-state-conflict")
        marker = self.state() / "vault.json"
        marker.unlink()
        self.layout.create_external(self.vault, "external")
        (self.state() / JOURNAL).write_bytes(OTHER_RECORD)
        self.refused("moved-state-conflict")
        (self.state() / JOURNAL).unlink()
        old_marker = self.state(self.old) / "vault.json"
        old_marker.write_text(old_marker.read_text().replace(str(self.old), str(self.root / "third")))
        self.refused("state-layout-mismatch")

    def assert_moved(self, *args):
        self.apply(*SWITCH, *args)
        self.assertEqual((self.vault / ".git" / JOURNAL).read_bytes(), self.record)
        self.assert_switched("first")

    def test_moved_from_may_be_a_symlink_to_the_new_place(self):
        self.move()
        self.old.symlink_to(self.vault)
        old_state = self.layout._root_for(str(self.old))
        warnings = self.preview(*SWITCH)["plan"]["switch"]["warnings"]
        self.assertTrue(any("no ownership record" in line and "--moved-from" in line for line in warnings), warnings)
        self.assert_moved("--moved-from", str(self.old))
        self.assertEqual([name for name in (JOURNAL, "vault.json") if (old_state / name).exists()], [])

    def test_moved_from_may_differ_from_the_new_path_in_case_only(self):
        self.vault = self.root / "VAULT"
        self.old.rename(self.vault)
        if not (self.root / "vault").exists():
            self.skipTest("the file system is case-sensitive, so the old path is simply gone")
        self.assert_moved("--moved-from", str(self.old))

    def test_a_missing_configured_path_without_a_recorded_index_may_only_be_unmounted(self):
        self.old.rename(self.root / "unmounted")
        self.vault = self.root / "another"
        subprocess.run(["git", "init", "-q", str(self.vault)], env=self.env, check=True)
        (self.vault / "wiki").mkdir()
        (self.vault / "wiki/index.md").write_text("# Another vault\n")
        self.refused("moved-from-unproven", *SWITCH)
        self.assertTrue((self.state(self.old) / "vault.json").is_file())
        warnings = self.preview(*SWITCH, "--moved-from", str(self.old))["plan"]["switch"]["warnings"]
        self.assertTrue(any("unchanged" in line and str(self.old) in line for line in warnings), warnings)

    def test_doctor_points_an_orphaned_state_at_the_flag(self):
        self.move()
        self.config.write_text(json.dumps({**self.config_value(), "vaultPath": str(self.vault)}))
        doctor = json.loads(self.run_process([sys.executable, CLI, "doctor", "--vault", self.vault, "--json"]).stdout)
        self.assertIn("--moved-from", json.dumps(doctor["sync"]))


class UnfinishedTests(Base):
    """``unfinished-work`` names commands that work: they are run as printed."""

    def follow(self, error):
        commands = re.findall(r"`([^`]+)`", error)
        self.assertTrue(commands, error)
        for command in commands:
            words, environment = shlex.split(command), dict(self.env)
            while "=" in words[0]:
                name, _, value = words.pop(0).partition("=")
                environment[name] = value
            result = subprocess.run(words, env=environment, cwd=self.root, capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, check=False)
            self.assertEqual(result.returncode, 0, f"{command}\n{result.stdout}{result.stderr}")

    def pending_retry(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        value = json.loads(path.read_text()) if path.exists() else {"version": 2, "vault": str(self.vault), "pending": {}}
        path.write_text(json.dumps({**value, "retrieval": {"token": "left", "owner": "claude:first"}}))

    def move(self):
        old = self.vault
        self.vault = self.root / "moved"
        old.rename(self.vault)
        return old

    def test_a_retrieval_retry_names_the_build_that_clears_it(self):
        self.start_external()
        self.pending_retry(self.state() / "lifecycle/state.json")
        error = self.refused("unfinished-work", *SWITCH)
        self.assertIn(" build ", error)
        self.follow(error)
        self.apply(*SWITCH)
        self.assert_switched("first")

    def test_a_retrieval_retry_in_a_folder_that_is_not_carried_over_is_ignored(self):
        self.start_external()
        self.pending_retry(self.state() / "lifecycle/state.json")
        self.pending_retry(self.vault / ".vault-meta/lifecycle/state.json")
        (self.state() / "lifecycle/state.json").unlink()
        self.preview(*SWITCH)  # left in .vault-meta by an earlier obsidian-git period
        (self.vault / ".vault-meta/lifecycle/state.json").unlink()
        self.pending_retry(self.state() / "lifecycle/state.json")
        self.move()
        self.apply(*SWITCH)  # left at the old path of a moved vault
        self.assert_switched("first")

    def test_pending_writes_of_a_moved_vault_are_finished_at_the_old_path(self):
        self.start_external()
        content, event = self.write_event(self.vault / "wiki/pending.md")
        self.assertEqual(self.hook("prewrite", event).stdout.strip(), "")
        (self.vault / "wiki/pending.md").write_text(content)
        self.assertEqual(self.hook("postwrite", event).returncode, 0)
        self.move()
        error = self.refused("unfinished-work", *SWITCH)
        self.assertIn("an unfinished lifecycle update", error)
        self.follow(error)
        self.apply(*SWITCH)
        self.assert_switched("first", "pending")

    def test_an_unfinished_batch_of_a_moved_vault_is_recovered_at_the_old_path(self):
        self.start_external()
        batch = load_source("osb_owner_switch_unfinished", str(SCRIPTS / "wiki_batch.py"))
        bundle = {"version": 1, "operations": [{"path": "wiki/batched.md", "expectedHash": None,
                                                "content": "---\ntype: note\ntitle: Batched\ndescription: A page.\n---\n"}]}
        with mock.patch.dict(os.environ, self.env, clear=True):
            plan_hash = batch.inspect(self.vault, bundle, self.config)["planHash"]
            with self.assertRaises(OSError):
                batch.apply(self.vault, bundle, self.config, plan_hash,
                            on_persisted=mock.Mock(side_effect=OSError("interrupted")))
        self.move()
        error = self.refused("unfinished-work", *SWITCH)
        self.assertIn("batch-recover", error)
        self.follow(error)
        self.apply(*SWITCH)
        self.assert_switched("first", "batched")


class RefusalTests(Base):
    def test_cloud_folders(self):
        for name in ("Library/CloudStorage/GoogleDrive-a/My Drive", "Library/Mobile Documents/iCloud~md~obsidian/Documents"):
            with self.subTest(name):
                self.vault = self.home / name / "vault"
                self.start_external(write=False)
                self.assertIn("cloud-synced folder", self.refused("vault-in-cloud-folder"))
                # The same through a symlink from outside the cloud folder.
                link = self.root / f"link-{len(name)}"
                link.symlink_to(self.vault)
                real, self.vault = self.vault, link
                self.refused("vault-in-cloud-folder")
                self.config.unlink()

    def test_a_cloud_folder_reached_by_a_path_that_does_not_resolve_to_it(self):
        """macOS firmlinks are not symlinks: realpath keeps /System/Volumes/Data/... as it is."""
        cloud = self.home / "Library/CloudStorage"
        (cloud / "Drive/vault").mkdir(parents=True)
        (self.root / "alias").symlink_to(self.home / "Library")
        cloud_root = self.bootstrap.owner_switch._cloud_root
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            with mock.patch.object(os.path, "realpath", os.path.abspath):  # stands in for the firmlink
                self.assertEqual(cloud_root(str(self.root / "alias/CloudStorage/Drive/vault")), str(cloud))
            self.assertIsNone(cloud_root(str(self.root)))  # Mobile Documents does not exist
            firmlink = Path("/System/Volumes/Data") / (cloud / "Drive/vault").relative_to("/")
            if firmlink.exists():
                self.assertEqual(cloud_root(str(firmlink)), str(cloud))

    def test_a_repository_kept_in_a_cloud_folder(self):
        self.vault.mkdir()
        cloud = self.home / "Library/CloudStorage/Dropbox"
        cloud.mkdir(parents=True)
        self.git("init", "-q", f"--separate-git-dir={cloud / 'repo.git'}")
        self.start_external(git=False, write=False)
        self.assertIn(str(cloud), self.refused("vault-in-cloud-folder"))

    def test_online_only_files(self):
        self.start_external(write=False)
        with mock.patch.object(self.bootstrap.owner_switch.drive_hygiene, "online_only_pages", return_value={"count": 1}):
            with self.assertRaisesRegex(ValueError, "vault-in-cloud-folder"):
                self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git")

    def test_no_repository_is_never_created(self):
        self.start_external(git=False)
        self.assertIn("git init", self.refused("git-worktree-required"))
        self.assertFalse((self.vault / ".git").exists())

    def test_tracked_derived_files_and_ineffective_ignore_rules(self):
        self.start_external()
        cache = self.vault / ".vault-meta/retrieval/bm25.json"
        cache.parent.mkdir(parents=True)
        cache.write_text("{}")
        self.git("add", "-f", str(cache))
        self.assertIn(".vault-meta/retrieval/bm25.json", self.refused("derived-state-tracked"))
        self.git("rm", "-q", "--cached", str(cache))
        (self.vault / ".vault-meta/.gitignore").write_text("!okf-index-ownership.json\n")
        self.refused("cache-exclusions-ineffective")

    def test_unfinished_work_in_either_place(self):
        self.start_external()
        for life in (self.state() / "lifecycle", self.vault / ".vault-meta/lifecycle"):
            batches = life / "batches"
            batches.mkdir(parents=True, exist_ok=True)
            with self.subTest(life=life, kind="batch"):
                journal = batches / ("a" * 64 + ".json")
                journal.write_text('{"phase":"applying"}')
                self.assertIn(str(life), self.refused("unfinished-work"))
                journal.unlink()
            with self.subTest(life=life, kind="lifecycle"):
                state = life / "state.json"
                saved = state.read_bytes() if state.exists() else None
                state.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": {"wiki/x.md": {}}}))
                self.refused("unfinished-work")
                state.unlink() if saved is None else state.write_bytes(saved)
        self.preview(*SWITCH)

    def test_unreadable_state_refuses(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.start_external()
        life = self.state() / "lifecycle"
        mode = stat.S_IMODE(life.stat().st_mode)
        life.chmod(0)
        self.addCleanup(life.chmod, mode)
        result, output = self.cli(*SWITCH)
        self.assertEqual((result.returncode, output["code"]), (1, "unfinished-work"), result.stdout)

    def test_the_switch_needs_configure(self):
        self.start_external()
        self.refused("sync-owner-switch-requires-configure", "--sync-owner", "obsidian-git")
        self.refused("sync-owner-switch-requires-configure", "--moved-from", str(self.root / "x"))
        # A scaffold-only run without the flag keeps the stored external owner, as before.
        self.assertNotIn("switch", self.preview()["plan"])


def run_in_parallel():
    """Run each test in its own process, one per core: in one process this file needs over six minutes.

    Every test has its own temporary folders; separate processes are needed because ``setUp`` patches ``os.environ``.
    """
    suites = unittest.defaultTestLoader.loadTestsFromModule(sys.modules["__main__"])
    names = [test.id().removeprefix("__main__.") for suite in suites for test in suite]
    # These start several waiting writers with deadlines, so they run alone.
    alone = [name for name in names if name.startswith("ConcurrentWriteTests.")]

    def run(name):
        result = subprocess.run([sys.executable, __file__, name], stdin=subprocess.DEVNULL, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        passed = result.returncode == 0 and "Ran 1 test " in result.stdout
        print(f"{'ok' if passed else 'FAILED'} {name}" + ("" if passed else f"\n{result.stdout}"), flush=True)
        return passed

    with ThreadPoolExecutor(os.cpu_count()) as pool:
        passed = list(pool.map(run, [name for name in names if name not in alone]))
    passed += [run(name) for name in alone]
    print(f"Ran {len(passed)} tests, {passed.count(False)} failed")
    return 0 if passed and all(passed) else 1


if __name__ == "__main__":
    if len(sys.argv) > 1:
        unittest.main()
    sys.exit(run_in_parallel())
