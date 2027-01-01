#!/usr/bin/env python3
"""`setup --sync-owner`: external/none owners keep every package-written file outside the vault.

Everything runs under a temporary HOME, XDG_STATE_HOME and OBSIDIAN_AGENT_CONFIG.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CLI = SCRIPTS / "obsidian-second-brain.py"
BOOTSTRAP = SCRIPTS / "bootstrap-vault.py"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source  # noqa: E402

JOURNAL = b'{"schema":1,"entries":{"wiki/index.md":{"post":"abc"}}}\n'


def snapshot(*roots: Path) -> dict:
    result = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted([root, *root.rglob("*")]):
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
            result[str(path)] = digest
    return result


class SyncOwnerSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        self.config = self.root / "cfg" / "properties.json"
        self.state = self.root / "state"
        self.env = {**os.environ, "HOME": str(self.root / "home"), "XDG_STATE_HOME": str(self.state),
                    "OBSIDIAN_AGENT_CONFIG": str(self.config), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)
        self.bootstrap = load_source("osb_sync_owner_bootstrap", str(BOOTSTRAP))
        self.layout = self.bootstrap.state_layout

    # -- helpers -------------------------------------------------------------
    def cli(self, *args):
        result = subprocess.run([sys.executable, str(CLI), "setup", "--vault", str(self.vault), *args, "--json"],
                                env=self.env, text=True, capture_output=True, cwd=self.root)
        return result, json.loads(result.stdout)

    def direct(self, *args):
        return subprocess.run([sys.executable, str(BOOTSTRAP), "--vault", str(self.vault), *args],
                              env=self.env, text=True, capture_output=True, cwd=self.root)

    def preview(self, *args):
        result, output = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output

    def apply(self, *args):
        output = self.preview(*args)
        result, applied = self.cli(*args, "--apply", "--confirm", output["planHash"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return output, applied

    def write_config(self, value):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps(value), encoding="utf-8")

    def state_dir(self) -> Path:
        return self.layout.external_root(self.vault)

    def marker_owner(self):
        return json.loads((self.state_dir() / "vault.json").read_text())["syncOwner"]

    def git_vault_with_journal(self):
        self.vault.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        (self.vault / ".git" / "okf-index-ownership.json").write_bytes(JOURNAL)
        meta = self.vault / ".vault-meta" / "retrieval"
        meta.mkdir(parents=True)
        (meta / "bm25.json").write_text("{}")
        self.write_config({"vaultPath": str(self.vault), "custom": 1})

    # -- rule 1 and 2: new versus existing config ----------------------------
    def test_new_config_requires_an_owner_and_names_the_choices(self):
        self.vault.mkdir()
        before = snapshot(self.vault, self.config.parent, self.state)
        result, error = self.cli("--configure")
        self.assertEqual((result.returncode, error["code"]), (1, "sync-owner-required"))
        for owner in ("obsidian-git", "external", "none"):
            self.assertIn(owner, error["error"])
        direct = self.direct("--configure")
        self.assertEqual(direct.returncode, 1)
        self.assertIn("sync-owner-required", direct.stderr)
        self.assertEqual(snapshot(self.vault, self.config.parent, self.state), before)
        # Scaffold-only never creates a config, so it needs no owner.
        self.assertEqual(self.cli()[0].returncode, 0)

    def test_preview_is_judged_for_the_requested_owner(self):
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki/index.md").write_text("# Files\n")
        for owner in ("none", "external"):
            output = self.preview("--configure", "--sync-owner", owner)
            workflow = next(stage for stage in output["readiness"]["stages"] if stage["name"] == "workflow")
            self.assertEqual((workflow["syncOwner"], workflow["reason"]), (owner, "config-missing"))
            self.assertNotIn("obsidian-git", json.dumps(output["readiness"]))
            action = output["nextActions"][0]
            self.assertEqual((action["code"], action["manual"], action["argv"][-2:]), ("preview-configure", False, ["--sync-owner", owner]))

    def test_an_unchanged_configure_reports_no_update(self):
        first = self.preview("--configure", "--sync-owner", "none")["plan"]
        self.assertTrue(first["syncOwner"]["configUpdated"])
        self.apply("--configure", "--sync-owner", "none")
        again = self.preview("--configure")["plan"]
        self.assertEqual((again["writes"], again["syncOwner"]["configUpdated"], again["configStatus"]["migration"]), ([], False, False))
        changed = self.preview("--configure", "--sync-owner", "external")["plan"]
        self.assertEqual((changed["syncOwner"]["configUpdated"], changed["configStatus"]["migration"]), (True, True))

    def test_existing_config_keeps_its_value_and_never_gains_the_key(self):
        self.vault.mkdir()
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True)
        (plugin / "manifest.json").write_text('{"id":"obsidian-git","version":"2.39.0"}')
        (plugin / "data.json").write_text("{}")
        (self.vault / ".obsidian/community-plugins.json").write_text('["obsidian-git"]')
        self.write_config({"vaultPath": None})
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True)
        self.assertNotIn("sync.owner", plan["configDifferences"])
        self.assertNotIn("syncOwner", plan)
        self.assertNotIn("sync", json.loads(plan["writes"][0]["content"]))
        # The flag equal to the stored (default) value changes nothing, not even the plan hash.
        same = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="obsidian-git")
        self.assertEqual(self.bootstrap.digest(same), self.bootstrap.digest(plan))

    def test_stored_external_owner_is_kept_without_the_flag(self):
        self.apply("--configure", "--sync-owner", "none")
        self.assertEqual(self.preview("--configure")["plan"]["syncOwner"]["owner"], "none")
        self.assertEqual(self.marker_owner(), "none")

    # -- rule 3: explicit change and plan hash --------------------------------
    def test_plan_hash_covers_the_resulting_owner(self):
        self.vault.mkdir()
        self.write_config({"vaultPath": str(self.vault), "sync": {"owner": "obsidian-git", "other": 1}})
        plans = {owner: self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner=owner)
                 for owner in ("external", "none")}
        self.assertNotEqual(self.bootstrap.digest(plans["external"]), self.bootstrap.digest(plans["none"]))
        self.assertEqual(plans["none"]["configDifferences"]["sync.owner"], {"from": "obsidian-git", "to": "none"})
        written = json.loads(plans["none"]["writes"][0]["content"])
        self.assertEqual(written["sync"], {"owner": "none", "other": 1})
        # Scaffold-only changes the marker, never the config, and still binds the owner.
        scaffold = {owner: self.bootstrap.digest(self.bootstrap.plan_for(self.vault, self.config, sync_owner=owner))
                    for owner in ("external", "none")}
        self.assertNotEqual(scaffold["external"], scaffold["none"])

    # -- rule 4: external never touches .obsidian, .gitignore, Git, .vault-meta
    def test_external_apply_on_a_non_git_vault_without_obsidian(self):
        preview, applied = self.apply("--configure", "--sync-owner", "external")
        probe = preview["plan"]["filesystemProbe"]
        self.assertIn("temporary", probe["note"])
        self.assertTrue(applied["filesystemProbe"]["allOk"])
        self.apply("--sync-owner", "external")
        self.assertEqual(self.marker_owner(), "external")
        self.assertEqual(json.loads(self.config.read_text()),
                         {"vaultPath": str(self.vault), "sync": {"owner": "external"}, "python": sys.executable})
        self.assertTrue((self.vault / "wiki/index.md").is_file() and (self.vault / "wiki/quickstart.md").is_file())
        for name in (".obsidian", ".gitignore", ".vault-meta", ".git"):
            self.assertFalse((self.vault / name).exists(), name)
        self.assertEqual(sorted(path.name for path in self.vault.iterdir()), ["wiki"], "the probe directory is removed")
        self.assertTrue((self.state_dir() / "okf-index-ownership.json").is_file())
        # Repeat run: nothing to do, and nothing to probe.
        for args in (("--configure",), ()):
            repeat = self.preview(*args)["plan"]
            self.assertEqual((repeat["directories"], repeat["writes"]), ([], []))
            self.assertNotIn("filesystemProbe", repeat)
            self.assertEqual(repeat["syncOwner"]["markerAction"], "none")

    def test_external_configure_runs_no_git_and_reads_no_obsidian(self):
        self.git_vault_with_journal()
        (self.vault / ".obsidian").mkdir()
        (self.vault / ".obsidian" / "community-plugins.json").write_text("not json")
        ignore = self.vault / ".gitignore"
        ignore.write_text("keep\n")
        real_run = subprocess.run
        calls = []

        def spy(argv, *args, **kwargs):
            calls.append(list(argv))
            return real_run(argv, *args, **kwargs)

        reads = []
        real_read_text = Path.read_text

        def spy_read(path, *args, **kwargs):
            reads.append(str(path))
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(subprocess, "run", spy), mock.patch.object(Path, "read_text", spy_read):
            plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        self.assertFalse(plan["ignoreDiffs"] or plan["ignoreDiagnostics"] or plan["profileDiffs"])
        self.assertFalse([item for item in plan["writes"] if item["path"] != str(self.config)])
        # Only the read-only rev-parse that locates the journal to copy; no ignore or tracked-file probe.
        self.assertEqual([argv[3] for argv in calls if argv[0] == "git" and argv[3] != "rev-parse"], [], calls)
        self.assertFalse([path for path in reads if "/.obsidian/" in path or path.endswith(".gitignore")], reads)
        self.apply("--configure", "--sync-owner", "external")
        self.assertEqual(ignore.read_text(), "keep\n")
        self.assertEqual((self.vault / ".obsidian" / "community-plugins.json").read_text(), "not json")

    def test_probe_failure_writes_nothing_and_runs_before_every_write(self):
        self.vault.mkdir()
        output = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        before = snapshot(self.root)
        seen = {}

        def failing(directory):
            seen["state"] = self.state.exists()
            seen["config"] = self.config.exists()
            seen["wiki"] = (self.vault / "wiki").exists()
            return {"allOk": False, "checks": {"hardLink": {"ok": False, "detail": "EPERM: no links"},
                                               "flockExclusive": {"ok": True, "detail": "fine"}}}

        with mock.patch.object(self.bootstrap.fs_probe, "probe", failing):
            with self.assertRaises(self.bootstrap.NamedError) as caught:
                self.bootstrap.apply_plan(output)
        self.assertEqual(caught.exception.code, "filesystem-probe-failed")
        self.assertIn("hardLink: EPERM: no links", str(caught.exception))
        self.assertNotIn("flockExclusive", str(caught.exception))
        self.assertEqual(seen, {"state": False, "config": False, "wiki": False})
        self.assertEqual(snapshot(self.root), before)

    def test_probe_refusal_through_the_cli_names_the_code(self):
        self.vault.mkdir()
        output = self.preview("--sync-owner", "none")
        module = load_source("osb_sync_owner_cli", str(CLI))
        failing = {"allOk": False, "checks": {"atomicReplace": {"ok": False, "detail": "boom"}}}
        bootstrap = module.load_source("wiki_cli_bootstrap", str(BOOTSTRAP))
        with mock.patch.object(bootstrap.fs_probe, "probe", return_value=failing):
            with self.assertRaises(module.SetupError) as caught:
                module.setup(str(self.vault), False, True, output["planHash"], "none")
        self.assertEqual(caught.exception.code, "filesystem-probe-failed")
        self.assertFalse(self.state.exists())

    def test_failure_after_the_state_layout_removes_what_this_run_created(self):
        self.vault.mkdir()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        with mock.patch.object(self.bootstrap, "_directory_fd", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.bootstrap.apply_plan(plan)
        self.assertFalse((self.state_dir() / "vault.json").exists())
        self.assertFalse(self.state_dir().exists())
        self.assertFalse(self.config.exists())

    # -- rollback leaves foreign state files alone (BUG-07) ------------------
    def fail_apply(self, plan, substitute):
        """Fail ``apply_plan`` right after the state layout exists, once ``substitute`` has changed it."""
        def failing(*args):
            substitute()
            raise OSError("disk full")

        with mock.patch.object(self.bootstrap, "_directory_fd", side_effect=failing):
            with self.assertRaises((OSError, ValueError)) as caught:
                self.bootstrap.apply_plan(plan)
        self.assertIn("disk full", str(caught.exception))
        return str(caught.exception)

    def test_rollback_preserves_a_substituted_journal_copy_and_still_removes_the_marker(self):
        def edited(path):
            path.write_bytes(b"\xff foreign")

        def directory(path):
            path.unlink()
            path.mkdir()

        self.git_vault_with_journal()
        journal = self.state_dir() / "okf-index-ownership.json"
        for substitute in (edited, directory):
            with self.subTest(substitute.__name__):
                plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
                message = self.fail_apply(plan, lambda: substitute(journal))
                self.assertTrue(message.endswith(f": {journal}"), message)
                self.assertFalse((self.state_dir() / "vault.json").exists())
                if substitute is edited:
                    self.assertEqual(journal.read_bytes(), b"\xff foreign")
                    journal.unlink()
                else:
                    self.assertTrue(journal.is_dir())

    def test_a_refusal_keeps_its_code_when_rollback_leaves_something(self):
        self.git_vault_with_journal()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        real_create = self.layout.create_external

        def create_beside_a_foreign_journal(*args):
            layout = real_create(*args)
            (layout.root / "okf-index-ownership.json").write_bytes(b"foreign")
            return layout

        with mock.patch.object(self.layout, "create_external", side_effect=create_beside_a_foreign_journal):
            with self.assertRaises(ValueError) as caught:
                self.bootstrap.apply_plan(plan)
        self.assertEqual(caught.exception.code, "ownership-journal-conflict")
        self.assertTrue(str(caught.exception).endswith(f": {self.state_dir()}"), caught.exception)
        self.assertEqual((self.state_dir() / "okf-index-ownership.json").read_bytes(), b"foreign")
        self.assertFalse((self.state_dir() / "vault.json").exists())

    def test_rollback_preserves_a_replaced_marker(self):
        self.vault.mkdir()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        marker = self.state_dir() / "vault.json"

        def replace():
            marker.unlink()
            marker.write_bytes(b"foreign")

        message = self.fail_apply(plan, replace)
        self.assertEqual(marker.read_bytes(), b"foreign")
        self.assertTrue(message.endswith(f": {marker}"), message)

    def test_rollback_restores_the_previous_marker_only_over_its_own(self):
        self.vault.mkdir()
        self.apply("--configure", "--sync-owner", "external")
        marker = self.state_dir() / "vault.json"
        original = marker.read_bytes()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="none")
        self.assertNotIn(":", self.fail_apply(plan, lambda: None))
        self.assertEqual(marker.read_bytes(), original)

        foreign = []

        def reformat():
            foreign.append(json.dumps(json.loads(marker.read_text()), indent=2).encode())
            marker.write_bytes(foreign[0])

        message = self.fail_apply(plan, reformat)
        self.assertEqual(marker.read_bytes(), foreign[0])
        self.assertTrue(message.endswith(f": {marker}"), message)

    def two_index_vault(self) -> Path:
        page = self.vault / "wiki" / "topic" / "page.md"  # so that a scaffold creates two indexes
        page.parent.mkdir(parents=True)
        page.write_text("---\ntype: note\ntitle: Page\ndescription: A page.\n---\n# Page\n")
        return page

    def apply_failing_on_the_second_index(self, plan, before_failing=None):
        real_record = self.bootstrap.record_created
        recorded = []

        def fail_on_the_second(*args):
            if recorded:
                if before_failing:
                    before_failing(*args)  # then the real call refuses
                    real_record(*args)
                raise OSError("a later index changed")
            recorded.append(args)
            real_record(*args)

        with mock.patch.object(self.bootstrap, "record_created", side_effect=fail_on_the_second):
            with self.assertRaises((OSError, ValueError)) as caught:
                self.bootstrap.apply_plan(plan)
        return str(caught.exception)

    def test_rollback_removes_a_journal_copy_that_this_run_also_extended(self):
        self.git_vault_with_journal()
        self.config.unlink()
        # Unlike the opaque JOURNAL bytes, one the middleware can load and add its entries to.
        (self.vault / ".git" / "okf-index-ownership.json").write_text('{"schema":1,"entries":{}}\n')
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        self.assertIn("ownershipJournalCopy", plan)
        self.assertEqual(self.apply_failing_on_the_second_index(plan), "a later index changed")
        self.assertFalse(self.state_dir().exists())
        self.assertEqual([path.name for path in (self.vault / "wiki").rglob("*") if path.is_file()], ["page.md"])

    def test_rollback_removes_the_journal_and_lock_that_this_run_created(self):
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        self.assertEqual(self.apply_failing_on_the_second_index(plan), "a later index changed")
        self.assertFalse(self.state_dir().exists())

    def test_rollback_names_only_the_index_that_changed_under_the_ownership_record(self):
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        edited = []

        def edit(vault, rel, *_):
            edited.append(Path(vault) / rel)
            edited[0].write_bytes(b"foreign\n")

        message = self.apply_failing_on_the_second_index(plan, before_failing=edit)
        self.assertTrue(message.endswith(f"or could not be removed: {edited[0]}"), message)
        self.assertEqual(edited[0].read_bytes(), b"foreign\n")
        self.assertFalse(self.state_dir().exists())

    def test_rollback_removes_the_state_folder_after_index_sync_refuses_a_concurrent_edit(self):
        page = self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        index = page.parent / "index.md"
        real_run = subprocess.run

        def edit_before_sync(args, **kwargs):
            if str(args[1]).endswith("sync.py"):
                index.write_bytes(b"<!-- Generated by OKF middleware; do not edit. -->\nforeign\n")
            return real_run(args, **kwargs)

        with mock.patch.object(self.bootstrap.subprocess, "run", side_effect=edit_before_sync):
            with self.assertRaisesRegex(ValueError, "index synchronization failed") as caught:
                self.bootstrap.apply_plan(plan)
        self.assertTrue(str(caught.exception).endswith(f"or could not be removed: {index}"), caught.exception)
        self.assertIn(b"foreign", index.read_bytes())
        self.assertFalse(self.state_dir().exists())

    def test_rollback_leaves_a_journal_copy_that_gained_another_record(self):
        self.git_vault_with_journal()
        self.config.unlink()
        (self.vault / ".git" / "okf-index-ownership.json").write_text('{"schema":1,"entries":{}}\n')
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        journal = self.state_dir() / "okf-index-ownership.json"

        def record_another(*_):
            value = json.loads(journal.read_text())
            value["entries"]["wiki/other/index.md"] = {"path": "wiki/other/index.md", "before": None, "after": "abc"}
            journal.write_text(json.dumps(value))
            raise OSError("a later index changed")

        with mock.patch.object(self.bootstrap, "record_created", side_effect=record_another):
            with self.assertRaisesRegex(ValueError, "a later index changed") as caught:
                self.bootstrap.apply_plan(plan)
        self.assertIn(str(journal), str(caught.exception))
        self.assertIn("wiki/other/index.md", json.loads(journal.read_text())["entries"])

    def test_rollback_keeps_a_journal_that_records_an_index_it_leaves_behind(self):
        self.vault.mkdir()
        self.apply("--configure", "--sync-owner", "external")
        plan = self.bootstrap.plan_for(self.vault, self.config)
        new = self.vault / "wiki" / "new"
        real_run = subprocess.run

        def add_a_folder_before_sync(args, **kwargs):
            if str(args[1]).endswith("sync.py"):
                new.mkdir()
                (new / "p.md").write_text("---\ntype: note\ntitle: P\ndescription: A page.\n---\n# P\n")
            return real_run(args, **kwargs)

        with mock.patch.object(self.bootstrap.subprocess, "run", side_effect=add_a_folder_before_sync):
            with self.assertRaisesRegex(ValueError, "index synchronization failed") as caught:
                self.bootstrap.apply_plan(plan)
        journal = self.state_dir() / "okf-index-ownership.json"
        self.assertTrue((new / "index.md").is_file())
        self.assertIn(str(journal), str(caught.exception))
        (new / "q.md").write_text("---\ntype: note\ntitle: Q\ndescription: A page.\n---\n# Q\n")
        result = subprocess.run([sys.executable, str(self.bootstrap.MIDDLEWARE / "sync.py"), str(self.vault), "--no-adopt"],
                                env=self.env, text=True, capture_output=True)
        self.assertIn("[WRITE] wiki/new/index.md", result.stdout, result.stdout + result.stderr)

    def test_a_conflicting_kept_journal_is_resolved_as_documented(self):
        self.git_vault_with_journal()
        self.config.unlink()
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        journal = self.state_dir() / "okf-index-ownership.json"

        def record_another(*_):
            value = json.loads(journal.read_text())
            value["entries"]["wiki/other/index.md"] = {"path": "wiki/other/index.md", "before": None, "after": "abc"}
            journal.write_text(json.dumps(value))
            raise OSError("a later index changed")

        with mock.patch.object(self.bootstrap, "record_created", side_effect=record_another):
            with self.assertRaisesRegex(ValueError, "a later index changed"):
                self.bootstrap.apply_plan(plan)
        with self.assertRaisesRegex(ValueError, "already holds a different ownership journal"):
            self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        own = self.vault / ".git" / "okf-index-ownership.json"
        before, kept = json.loads(own.read_text())["entries"], json.loads(journal.read_text())["entries"]
        self.assertEqual({**kept, **before}, kept)
        own.write_bytes(journal.read_bytes())
        self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")

    def test_scaffold_refuses_when_the_marker_disappears_before_the_index_sync(self):
        self.two_index_vault()  # without a config, so the sync step itself could not notice the lost marker
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        marker = self.state_dir() / "vault.json"
        real = self.bootstrap._public_parent_matches

        def matches(*args):
            marker.unlink(missing_ok=True)
            return real(*args)

        with mock.patch.object(self.bootstrap, "_public_parent_matches", side_effect=matches):
            with self.assertRaisesRegex((OSError, ValueError), "only an external state layout"):
                self.bootstrap.apply_plan(plan)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_an_unreadable_journal_does_not_stop_the_rollback(self):
        self.two_index_vault()
        plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
        journal = self.state_dir() / "okf-index-ownership.json"

        def damage(*_):
            journal.write_text("[" * 200000)
            raise OSError("a later index changed")

        with mock.patch.object(self.bootstrap, "record_created", side_effect=damage):
            with self.assertRaisesRegex(ValueError, "a later index changed") as caught:
                self.bootstrap.apply_plan(plan)
        self.assertIn(str(journal), str(caught.exception))
        self.assertTrue(journal.is_file())

    def test_rollback_leaves_the_lock_another_process_holds_or_replaced(self):
        holder = ("import sys; sys.path.insert(0, sys.argv[1]); import ownership\n"
                  "with ownership.locked(sys.argv[2]) as context:\n"
                  "    print('held', flush=True); sys.stdin.readline(); ownership._assert_lock(context)\n")
        self.two_index_vault()
        journal, lock = (self.state_dir() / f"okf-index-ownership.{suffix}" for suffix in ("json", "lock"))
        processes = []

        def hold(vault):
            process = subprocess.Popen([sys.executable, "-c", holder, str(self.bootstrap.MIDDLEWARE), str(vault)],
                                       env=self.env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE)
            processes.append(process)
            self.addCleanup(process.kill)
            self.assertEqual(process.stdout.readline(), "held\n")

        def replace(vault):
            # Made while the old lock exists: Linux may give a file created after its removal the same inode.
            replacement = lock.with_name("replacement")
            replacement.write_bytes(b"")
            replacement.replace(lock)

        real_record = self.bootstrap.record_created
        for interfere in (hold, replace):
            with self.subTest(interfere.__name__):
                plan = self.bootstrap.plan_for(self.vault, self.config, sync_owner="external")
                recorded = []

                def fail_on_the_second(*args):
                    if recorded:
                        interfere(args[0])
                        raise OSError("a later index changed")
                    recorded.append(args)
                    real_record(*args)

                with mock.patch.object(self.bootstrap, "record_created", side_effect=fail_on_the_second):
                    with self.assertRaises((OSError, ValueError)) as caught:
                        self.bootstrap.apply_plan(plan)
                if interfere is hold:  # the other process still finds the lock it holds
                    _, errors = processes[0].communicate("\n", timeout=30)
                    self.assertEqual((processes[0].returncode, errors), (0, ""))
                    self.assertIn(str(journal), str(caught.exception))
                    self.assertTrue(journal.is_file())
                self.assertIn(str(lock), str(caught.exception))
                self.assertTrue(lock.is_file())
                lock.unlink()
                journal.unlink(missing_ok=True)

    def test_external_scaffold_without_the_flag_keeps_todays_obsidian_directory(self):
        self.vault.mkdir()
        plan = self.bootstrap.plan_for(self.vault, self.config)
        self.assertIn(str(self.vault / ".obsidian"), plan["directories"])
        self.assertNotIn("syncOwner", plan)
        self.assertNotIn("filesystemProbe", plan)

    def test_a_refused_scaffold_states_the_reason_the_index_middleware_printed(self):
        self.vault.mkdir()
        self.apply("--configure", "--sync-owner", "external")
        self.write_config({"vaultPath": str(self.vault)})  # the marker now disagrees with the config
        plan = self.preview()
        result, error = self.cli("--apply", "--confirm", plan["planHash"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("index synchronization failed: [ERROR] .vault-meta (state-layout-unexpected", error["error"])

    def test_a_refused_scaffold_preview_states_the_reason_the_index_middleware_printed(self):
        (self.vault / "wiki/topic").mkdir(parents=True)
        (self.vault / "wiki/topic/Index.md").write_text("# Mine\n", encoding="utf-8")
        result, error = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("bundled index middleware failed: [ERROR] wiki/topic/index.md (reserved index spelling collision",
                      error["error"])

    def test_refusal_reasons_are_listed_once_and_bounded(self):
        def reason(lines):
            return self.bootstrap._sync_reason(subprocess.CompletedProcess([], 1, "\n".join(lines), "")).splitlines()

        self.assertEqual(reason(["[ERROR] a", "[OK] b", "[ERROR] a"]), ["[ERROR] a"])
        many = [f"[ERROR] {n}" for n in range(25)]
        self.assertEqual(reason(many), [*many[:20], "... and 5 more"])

    # -- rule 5: switching an existing Git vault -------------------------------
    def test_switch_copies_the_git_journal_byte_for_byte(self):
        self.git_vault_with_journal()
        original = self.vault / ".git" / "okf-index-ownership.json"
        guarded = (snapshot(self.vault / ".vault-meta"), original.read_bytes())
        preview, applied = self.apply("--configure", "--sync-owner", "external")
        copy = preview["plan"]["ownershipJournalCopy"]
        self.assertEqual((copy["source"], copy["destination"], copy["sha256"]),
                         (str(original), str(self.state_dir() / "okf-index-ownership.json"), hashlib.sha256(JOURNAL).hexdigest()))
        self.assertEqual((self.state_dir() / "okf-index-ownership.json").read_bytes(), JOURNAL)
        self.assertEqual((snapshot(self.vault / ".vault-meta"), original.read_bytes()), guarded)
        self.assertEqual(json.loads(self.config.read_text())["sync"], {"owner": "external"})
        self.assertEqual(json.loads(self.config.read_text())["custom"], 1)
        self.assertFalse((self.vault / ".gitignore").exists())
        self.assertEqual(self.marker_owner(), "external")
        repeat = self.preview("--configure")["plan"]
        self.assertEqual((repeat["directories"], repeat["writes"]), ([], []))
        self.assertNotIn("ownershipJournalCopy", repeat)

    def test_switch_copies_the_vault_meta_journal_of_a_non_git_vault(self):
        self.vault.mkdir()
        meta = self.vault / ".vault-meta"
        meta.mkdir()
        (meta / "okf-index-ownership.json").write_bytes(JOURNAL)
        (meta / "okf-index-ownership.lock").write_bytes(b"")
        self.write_config({"vaultPath": str(self.vault)})
        guarded = snapshot(meta)
        self.apply("--configure", "--sync-owner", "none")
        self.assertEqual((self.state_dir() / "okf-index-ownership.json").read_bytes(), JOURNAL)
        self.assertEqual(snapshot(meta), guarded)

    def test_switch_without_a_journal_copies_nothing(self):
        self.vault.mkdir()
        self.write_config({"vaultPath": str(self.vault)})
        preview, _ = self.apply("--configure", "--sync-owner", "external")
        self.assertNotIn("ownershipJournalCopy", preview["plan"])
        self.assertFalse((self.state_dir() / "okf-index-ownership.json").exists())

    def test_a_different_journal_in_the_state_directory_is_a_conflict(self):
        self.git_vault_with_journal()
        self.state_dir().mkdir(parents=True)
        (self.state_dir() / "okf-index-ownership.json").write_bytes(b"other\n")
        before = snapshot(self.root)
        result, error = self.cli("--configure", "--sync-owner", "external")
        self.assertEqual((result.returncode, error["code"]), (1, "ownership-journal-conflict"))
        self.assertEqual(snapshot(self.root), before)
        # An identical journal is accepted and nothing is copied.
        (self.state_dir() / "okf-index-ownership.json").write_bytes(JOURNAL)
        self.assertNotIn("ownershipJournalCopy", self.preview("--configure", "--sync-owner", "external")["plan"])

    def test_journal_changing_after_the_preview_is_refused_without_writes(self):
        self.git_vault_with_journal()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        (self.vault / ".git" / "okf-index-ownership.json").write_bytes(JOURNAL + b"x")
        before = snapshot(self.root)
        with self.assertRaises(ValueError):
            self.bootstrap.apply_plan(plan)
        self.assertEqual(snapshot(self.root), before)

    # -- rule 6: back to obsidian-git (test_owner_switch.py) and external <-> none
    def test_back_to_obsidian_git_needs_configure_and_a_git_worktree(self):
        self.apply("--configure", "--sync-owner", "external")
        before = snapshot(self.root)
        for args, code in ((("--configure", "--sync-owner", "obsidian-git"), "git-worktree-required"),
                           (("--sync-owner", "obsidian-git"), "sync-owner-switch-requires-configure")):
            result, error = self.cli(*args)
            self.assertEqual((result.returncode, error["code"]), (1, code))
        self.assertEqual(snapshot(self.root), before)

    def test_external_and_none_can_switch_and_the_marker_follows(self):
        self.apply("--configure", "--sync-owner", "external")
        preview, _ = self.apply("--configure", "--sync-owner", "none")
        self.assertEqual(preview["plan"]["syncOwner"]["markerAction"], "update")
        self.assertEqual(self.marker_owner(), "none")
        self.assertEqual(json.loads(self.config.read_text())["sync"]["owner"], "none")
        self.assertEqual(self.preview("--configure", "--sync-owner", "none")["plan"]["writes"], [])

    def test_a_marker_without_config_is_repaired_by_the_stored_owner(self):
        # What doctor's state-layout-missing action runs: configure with the stored owner.
        self.vault.mkdir()
        self.write_config({"vaultPath": str(self.vault), "sync": {"owner": "external"}, "python": sys.executable})
        preview, _ = self.apply("--configure", "--sync-owner", "external")
        self.assertEqual((preview["plan"]["writes"], preview["plan"]["syncOwner"]["markerAction"]), ([], "create"))
        self.assertEqual(self.marker_owner(), "external")

    # -- rule 8: obsidian-git is untouched ---------------------------------------
    def test_obsidian_git_scaffold_plan_is_unchanged_by_the_new_code(self):
        self.vault.mkdir()
        plan = self.bootstrap.plan_for(self.vault, self.config)
        self.assertFalse({"syncOwner", "filesystemProbe", "ownershipJournalCopy"} & plan.keys())
        self.assertIs(plan["pluginReady"], False)

    def test_human_preview_states_the_probe_and_the_copy(self):
        self.git_vault_with_journal()
        result = subprocess.run([sys.executable, str(CLI), "setup", "--vault", str(self.vault), "--configure",
                                 "--sync-owner", "external"], env=self.env, text=True, capture_output=True, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Filesystem probe:", result.stdout)
        self.assertIn("Copy ownership journal (original kept)", result.stdout)
        self.assertIn("--configure --sync-owner external --apply --confirm", result.stdout)

    # -- the stored owner belongs to the vault its config selects ----------------
    def other_vault_config(self, owner="external"):
        other = self.root / "other vault"
        other.mkdir(exist_ok=True)
        self.vault.mkdir(exist_ok=True)
        self.write_config({"vaultPath": str(other), "sync": {"owner": owner}})
        return other

    def test_an_owner_is_not_inherited_from_another_vaults_config(self):
        self.other_vault_config()
        plan = self.bootstrap._owner_plan(self.vault, self.config, False, None)
        self.assertEqual((plan["effective"], plan["stored"]), ("obsidian-git", None))
        configured = self.bootstrap._owner_plan(self.vault, self.config, True, None)
        self.assertEqual((configured["effective"], configured["stored"]), ("obsidian-git", None))
        # Today's refusal of a config that selects another vault is unchanged, and nothing was written.
        before = snapshot(self.root)
        result, error = self.cli()
        self.assertEqual((result.returncode, "points elsewhere" in error["error"]), (1, True))
        self.assertEqual(snapshot(self.root), before)

    def test_the_flag_is_not_checked_against_another_vaults_config_or_marker(self):
        other = self.other_vault_config()
        self.layout.create_external(other, "external")
        plan = self.bootstrap._owner_plan(self.vault, self.config, False, "obsidian-git")  # no switch: not this vault's
        self.assertEqual(plan["effective"], "obsidian-git")
        self.bootstrap.require_sync_owner(self.config, False, "none", self.vault)  # no mismatch against the other vault
        self.layout.create_external(self.vault, "external")
        with self.assertRaises(self.bootstrap.NamedError) as caught:
            self.bootstrap._owner_plan(self.vault, self.config, False, "obsidian-git")
        self.assertEqual(caught.exception.code, "sync-owner-switch-requires-configure")

    def test_an_unsafe_state_root_refuses_obsidian_git_when_the_owner_is_unknown(self):
        self.vault.mkdir()
        self.layout.create_external(self.vault, "external")
        app = self.state / "obsidian-second-brain"
        moved = self.root / "moved-app"
        app.rename(moved)
        app.symlink_to(moved, target_is_directory=True)
        # No config for this vault: its marker cannot be read safely, so the owner is unknown and setup refuses.
        with self.assertRaises(self.bootstrap.NamedError) as caught:
            self.bootstrap._owner_plan(self.vault, self.config, False, "obsidian-git")
        self.assertEqual(caught.exception.code, "state-layout-unsafe")
        self.assertFalse((self.vault / ".vault-meta").exists())
        # This vault's own obsidian-git config keeps tolerating the unsafe root, as for every obsidian-git write.
        self.write_config({"vaultPath": str(self.vault)})
        plan = self.bootstrap._owner_plan(self.vault, self.config, False, "obsidian-git")
        self.assertEqual(plan["effective"], "obsidian-git")

    def test_the_same_vault_is_compared_by_canonical_real_path(self):
        self.vault.mkdir()
        link = self.root / "link to vault"
        link.symlink_to(self.vault, target_is_directory=True)
        self.write_config({"vaultPath": str(link) + "/", "sync": {"owner": "external"}})
        plan = self.bootstrap._owner_plan(self.vault, self.config, False, None)
        self.assertEqual((plan["effective"], plan["stored"]), ("external", "external"))
        # A config that selects no vault yet is inherited only by --configure, which retargets it and keeps its sync block.
        self.write_config({"vaultPath": None, "sync": {"owner": "none"}})
        self.assertEqual(self.bootstrap._owner_plan(self.vault, self.config, False, None)["effective"], "obsidian-git")
        self.assertEqual(self.bootstrap._owner_plan(self.vault, self.config, True, None)["effective"], "none")

    def test_a_scaffold_flag_that_differs_from_this_vaults_stored_owner_is_refused(self):
        self.vault.mkdir()
        for stored, flag in ((None, "external"), ("obsidian-git", "none"), ("external", "none"), ("none", "external")):
            with self.subTest(stored=stored, flag=flag):
                value = {"vaultPath": str(self.vault)}
                if stored is not None:
                    value["sync"] = {"owner": stored}
                self.write_config(value)
                before = snapshot(self.root)
                for run in (lambda: self.cli("--sync-owner", flag), lambda: (self.direct("--sync-owner", flag), None)):
                    outcome = run()
                    if outcome[1] is not None:
                        self.assertEqual((outcome[0].returncode, outcome[1]["code"]), (1, "sync-owner-config-mismatch"))
                        self.assertIn("--configure", outcome[1]["error"])
                    else:
                        self.assertEqual(outcome[0].returncode, 1)
                        self.assertIn("sync-owner-config-mismatch", outcome[0].stderr)
                self.assertEqual(snapshot(self.root), before, "refusal wrote nothing, not even a marker")
                self.assertFalse(self.state.exists())
        # --configure is the way to change it, and the same value stays accepted.
        self.write_config({"vaultPath": str(self.vault), "sync": {"owner": "external"}})
        self.apply("--sync-owner", "external")
        self.assertEqual(self.marker_owner(), "external")
        self.apply("--configure", "--sync-owner", "none")
        self.assertEqual((self.marker_owner(), json.loads(self.config.read_text())["sync"]["owner"]), ("none", "none"))

    def test_vault_collisions_are_reported_before_a_symlinked_config_path(self):
        self.vault.mkdir()
        (self.vault / "wiki").write_text("a file where the wiki directory belongs")
        real = self.root / "real cfg"
        real.mkdir()
        (real / "properties.json").write_text("{}")
        linked = self.root / "linked cfg"
        linked.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "collision: .*wiki exists and is not a directory"):
            self.bootstrap.plan_for(self.vault, linked / "properties.json")
        (self.vault / "wiki").unlink()
        with self.assertRaisesRegex(ValueError, "refusing symlinked agent config path"):
            self.bootstrap.plan_for(self.vault, linked / "properties.json")

    # -- a probe folder that cannot be removed is a failed probe -------------------
    def test_a_probe_folder_that_cannot_be_removed_refuses_apply_and_names_it(self):
        self.vault.mkdir()
        plan = self.bootstrap.plan_for(self.vault, self.config, configure=True, sync_owner="external")
        before = snapshot(self.config.parent, self.state)
        with mock.patch.object(self.bootstrap.fs_probe.shutil, "rmtree", side_effect=OSError(13, "Permission denied")):
            with self.assertRaises(self.bootstrap.NamedError) as caught:
                self.bootstrap.apply_plan(plan)
        self.assertEqual(caught.exception.code, "filesystem-probe-failed")
        leftovers = [path.name for path in self.vault.iterdir() if path.name.startswith(".osb-fs-probe-")]
        self.assertEqual(len(leftovers), 1)
        self.assertIn(leftovers[0], caught.exception.detail)
        self.assertIn("cleanup", caught.exception.detail)
        self.assertEqual(snapshot(self.config.parent, self.state), before, "no marker, config or scaffold was written")
        self.assertFalse((self.vault / "wiki").exists())


if __name__ == "__main__":
    unittest.main()
