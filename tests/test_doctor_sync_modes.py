"""doctor and the session locator per sync.owner (obsidian-git, external, none). Disposable dirs, HOME and XDG_STATE_HOME only."""
from __future__ import annotations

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
MW = ROOT / "skills/wiki/scripts/okf_mw"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(MW))
import state_layout as SL  # noqa: E402

CLI = ROOT / "scripts/obsidian-second-brain.py"
HOOK = ROOT / "hooks/wiki-session.sh"
LOCATOR_PHRASE = "writes are guarded and validated"
TAILS = {"obsidian-git": "Obsidian Git-owned", "external": "externally owned", "none": "local-only"}
GIT_CODES = {"git-missing", "vault-not-git-worktree", "cache-exclusions-ineffective", "derived-state-tracked",
             "obsidian-git-missing", "obsidian-git-invalid", "obsidian-git-incompatible", "obsidian-git-disabled",
             "obsidian-settings-unsafe"}


def tree(*roots: Path) -> dict[str, tuple[str, int]]:
    """Every path under the roots with its content digest and mtime: any write, even a touch, changes it."""
    snapshot = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted([root, *root.rglob("*")]):
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
            snapshot[str(path)] = (digest, info.st_mtime_ns)
    return snapshot


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.xdg = self.root / "xdg state"
        self.home.mkdir()
        self.vault = self.root / "My Drive" / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki/index.md").write_text("# Index\n", encoding="utf-8")
        (self.vault / "wiki/coffee.md").write_text("---\ntype: note\n---\n# Coffee\n\nEspresso notes.\n", encoding="utf-8")
        self.config = self.root / "cfg" / "properties.json"
        self.config.parent.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg),
                    "OBSIDIAN_AGENT_CONFIG": str(self.config), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("OBSIDIAN_VAULT_PATH", "WIKI_MIDDLEWARE_DIR"):
            self.env.pop(name, None)
        for name in list(self.env):
            if name.startswith("GIT_"):
                self.env.pop(name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, owner=None, **extra):
        value = {"vaultPath": str(self.vault), **extra}
        if owner is not None:
            value["sync"] = {"owner": owner}
        self.config.write_text(json.dumps(value), encoding="utf-8")

    def external(self, owner, vault=None):
        """A configured vault of that owner whose state layout the reviewed setup would have created."""
        self.write_config(owner)
        return SL.create_external(vault or self.vault, owner)

    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, str(CLI), *args], env=env or self.env, cwd=self.root, text=True, capture_output=True)

    def doctor(self, env=None):
        result = self.run_cli("doctor", "--json", env=env)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return json.loads(result.stdout)

    @staticmethod
    def stage(report, name):
        return next(stage for stage in report["readiness"]["stages"] if stage["name"] == name)


class ExternalModeWorkflowTests(Base):
    def test_external_and_none_bypass_even_broken_parent_worktrees(self):
        import wiki_lifecycle
        (self.vault.parent / ".git").write_text("gitdir: ../missing-git-directory\n")
        for owner in ("external", "none"):
            with self.subTest(owner=owner):
                self.external(owner)
                with mock.patch.object(wiki_lifecycle, "git_worktree", side_effect=AssertionError("unexpected Git probe")):
                    self.assertEqual(wiki_lifecycle.exclusion_diagnostic(self.vault), [])
                self.assertEqual(self.stage(self.doctor(), "workflow")["status"], "ok")

    def test_external_and_none_vaults_without_git_or_obsidian_are_ready(self):
        self.assertFalse((self.vault / ".git").exists() or (self.vault / ".obsidian").exists())
        for owner in ("external", "none"):
            with self.subTest(owner=owner):
                layout = self.external(owner)
                # No git on PATH either: nothing in this mode needs it.
                env = {**self.env, "PATH": str(self.root / "no-binaries")}
                report = self.doctor(env)
                workflow = self.stage(report, "workflow")
                self.assertEqual((workflow["status"], workflow["reason"]), ("ok", None), workflow)
                self.assertEqual(workflow["syncOwner"], owner)
                self.assertEqual(workflow["appState"], "not-applicable")
                self.assertFalse(report["dependencies"]["git"])
                codes = {stage["reason"] for stage in report["readiness"]["stages"]}
                codes |= {action["code"] for action in report["readiness"]["nextActions"]}
                self.assertFalse(GIT_CODES & codes, codes)
                self.assertNotIn("obsidian-git", json.dumps(report["readiness"]["stages"]))
                exclusions = report["readiness"]["diagnostics"]["cacheExclusions"]
                self.assertEqual((exclusions["applicable"], exclusions["reason"]), (False, "state-outside-vault"))
                self.assertEqual(report["sync"]["owner"], owner)
                self.assertEqual(report["sync"]["stateLayout"], {"kind": "external", "directory": str(layout.root),
                                                                  "marker": str(layout.marker), "agreement": None})
                self.assertEqual(report["sync"]["advisories"], [])
                # Retrieval state is reported from the external directory, not .vault-meta.
                self.assertEqual(report["readiness"]["diagnostics"]["retrieval"]["index"], str(layout.root / "retrieval/bm25.json"))

    def test_generic_blockers_keep_their_order_before_the_state_agreement(self):
        self.external("external")
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "sync": {"owner": "external"}, "features": []}), encoding="utf-8")
        workflow = self.stage(self.doctor(), "workflow")
        self.assertEqual((workflow["status"], workflow["reason"], workflow["syncOwner"]), ("blocked", "config-invalid", "external"))
        other = self.root / "other"
        (other / "wiki").mkdir(parents=True)
        SL.create_external(other, "external")
        self.write_config("external")
        workflow = self.stage(self.doctor({**self.env, "OBSIDIAN_VAULT_PATH": str(other)}), "workflow")
        self.assertEqual(workflow["reason"], "config-selects-other-vault")
        self.config.write_text(json.dumps({"vaultPath": None, "sync": {"owner": "external"}}), encoding="utf-8")
        report = self.doctor({**self.env, "OBSIDIAN_VAULT_PATH": str(self.vault)})
        self.assertEqual(self.stage(report, "workflow")["reason"], "config-vault-null")

    def test_invalid_owner_blocks_as_config_invalid(self):
        self.write_config("dropbox")
        report = self.doctor()
        self.assertFalse(report["config"]["valid"])
        self.assertIn("sync-owner-invalid", report["config"]["error"])
        self.assertEqual(self.stage(report, "workflow")["reason"], "config-invalid")
        self.assertEqual((report["sync"]["owner"], report["sync"]["valid"]), (None, False))

    def test_missing_marker_blocks_with_the_state_layout_code_and_a_setup_action(self):
        for owner in ("external", "none"):
            with self.subTest(owner=owner):
                self.write_config(owner)
                report = self.doctor()
                workflow = self.stage(report, "workflow")
                self.assertEqual((workflow["status"], workflow["reason"], workflow["syncOwner"]), ("blocked", "state-layout-missing", owner))
                self.assertIn("refusing to write state into the vault", workflow["detail"])
                self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("workflow", "state-layout-missing"))
                self.assertEqual(report["sync"]["stateLayout"]["kind"], "vault-meta")
                self.assertIn("state-layout-missing", report["sync"]["stateLayout"]["agreement"])
                action = report["readiness"]["nextActions"][0]
                self.assertEqual(action["code"], "configure-external-state")
                self.assertEqual(action["argv"][2:], ["setup", "--vault", str(self.vault), "--configure", "--sync-owner", owner])
                self.assertEqual(action["env"], {"OBSIDIAN_AGENT_CONFIG": str(self.config)})
                self.assertTrue(action["manual"] and not action["mutates"])
                self.assertNotIn("--apply", action["argv"])
                self.assertFalse((self.vault / ".vault-meta").exists())

    def test_unusable_state_layout_codes_have_a_manual_inspection_action(self):
        layout = self.external("external")
        layout.marker.write_text("{not json", encoding="utf-8")
        report = self.doctor()
        self.assertEqual(self.stage(report, "workflow")["reason"], "state-layout-invalid")
        self.assertEqual(report["readiness"]["nextActions"][0]["code"], "inspect-state-layout")
        self.assertTrue(report["readiness"]["nextActions"][0]["manual"])
        layout.marker.write_text(json.dumps({"schemaVersion": 1, "vault": str(self.root / "another"), "syncOwner": "external"}), encoding="utf-8")
        self.assertEqual(self.stage(self.doctor(), "workflow")["reason"], "state-layout-mismatch")

    def test_obsidian_git_config_with_a_marker_is_blocked_after_the_usual_checks(self):
        self.write_config()
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True)
        (plugin / "manifest.json").write_text(json.dumps({"id": "obsidian-git", "version": "2.39.0"}), encoding="utf-8")
        (self.vault / ".obsidian/community-plugins.json").write_text(json.dumps(["obsidian-git"]), encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        (self.vault / ".gitignore").write_text("/.vault-meta/retrieval/\n/.vault-meta/lifecycle/\n/.vault-meta/okf-index-ownership.json\n"
                                               "/.vault-meta/okf-index-ownership.lock\n.obsidian/workspace.json\n.obsidian/workspace-mobile.json\n", encoding="utf-8")
        workflow = self.stage(self.doctor(), "workflow")
        self.assertEqual((workflow["status"], workflow["reason"], workflow["appState"]), ("ok", None, "not-probed"))
        SL.create_external(self.vault, "external")
        report = self.doctor()
        workflow = self.stage(report, "workflow")
        self.assertEqual((workflow["status"], workflow["reason"], workflow["syncOwner"]), ("blocked", "state-layout-unexpected", "obsidian-git"))
        self.assertEqual(report["readiness"]["nextActions"][0]["code"], "review-sync-owner")

    def test_human_report_names_the_owner_and_directory(self):
        layout = self.external("external")
        text = self.run_cli("doctor").stdout
        self.assertIn(f"Sync owner: external; state layout: external ({layout.root})", text)
        self.assertIn("Cache exclusions: sync.owner is \"external\"", text)
        layout.marker.unlink()
        self.assertIn("State layout problem: state-layout-missing", self.run_cli("doctor").stdout)
        quiet = self.root / "default"
        (quiet / "wiki").mkdir(parents=True)
        self.config.write_text(json.dumps({"vaultPath": str(quiet)}), encoding="utf-8")
        self.assertNotIn("Sync owner:", self.run_cli("doctor").stdout)


class AdvisoryTests(Base):
    def ghost(self, name="ghost"):
        """A state directory whose vault no longer exists, made through the real creator."""
        gone = self.root / name
        gone.mkdir()
        layout = SL.create_external(gone, "external")
        gone.rmdir()
        return layout, str(gone)

    def test_orphaned_state_lists_id_and_recorded_path_and_nothing_is_touched(self):
        self.external("external")
        layout, recorded = self.ghost()
        before = tree(self.vault, self.xdg, self.config.parent)
        report = self.doctor()
        advisory = next(item for item in report["sync"]["advisories"] if item["code"] == "orphaned-state")
        self.assertEqual(advisory["entries"], [{"id": layout.root.name, "vault": recorded, "syncOwner": "external"}])
        self.assertIn("never removes", advisory["detail"])
        text = self.run_cli("doctor").stdout
        self.assertIn("Advisory orphaned-state:", text)
        self.assertIn(f"{layout.root.name}\t{recorded}", text)
        self.assertEqual(tree(self.vault, self.xdg, self.config.parent), before, "doctor wrote or removed something")
        self.assertTrue(layout.root.is_dir())

    def test_orphaned_state_does_not_say_the_vault_is_gone(self):
        self.external("external")
        self.ghost()
        advisory = next(item for item in self.doctor()["sync"]["advisories"] if item["code"] == "orphaned-state")
        self.assertIn("recorded vault path was not found (moved, renamed, or on an unmounted drive)", advisory["detail"])
        self.assertNotIn("no longer exists", advisory["detail"])
        self.assertIn("only after confirming its vault is gone", advisory["detail"])

    def test_an_unsafe_state_root_is_advice_for_obsidian_git_and_a_refusal_otherwise(self):
        self.xdg.mkdir()
        (self.xdg / "obsidian-second-brain").write_text("not a directory")
        self.write_config()
        report = self.doctor()
        advisory = next(item for item in report["sync"]["advisories"] if item["code"] == "state-root-unsafe")
        self.assertIn("not a directory", advisory["detail"])
        self.assertIn("nothing is refused", advisory["detail"])
        self.assertIsNone(report["sync"]["stateLayout"]["agreement"])
        self.assertIn("Advisory state-root-unsafe:", self.run_cli("doctor").stdout)
        self.write_config("external")
        report = self.doctor()
        self.assertIsNone(next((item for item in report["sync"]["advisories"] if item["code"] == "state-root-unsafe"), None))
        self.assertTrue(report["sync"]["stateLayout"]["agreement"].startswith("state-layout-unsafe"))

    def test_symlinked_entries_are_reported_not_followed_and_junk_is_ignored(self):
        self.external("external")
        base = self.xdg / "obsidian-second-brain/vaults"
        target = self.root / "elsewhere"
        target.mkdir()
        (target / "vault.json").write_text(json.dumps({"schemaVersion": 1, "vault": str(self.root / "nowhere"), "syncOwner": "external"}))
        (base / "linked").symlink_to(target, target_is_directory=True)
        (base / "unreadable").mkdir()
        (base / "unreadable/vault.json").write_text("not json")
        (base / "stray.txt").write_text("x")
        advisory = next(item for item in self.doctor()["sync"]["advisories"] if item["code"] == "orphaned-state")
        self.assertEqual(advisory["entries"], [])
        self.assertEqual(advisory["symlinked"], ["linked"])
        self.assertEqual(advisory["unreadable"], 1)
        self.assertTrue((target / "vault.json").is_file())

    def test_the_scan_is_bounded(self):
        self.external("external")
        base = self.xdg / "obsidian-second-brain/vaults"
        for index in range(5):
            (base / f"{index:016d}").mkdir()
        scan = SL.orphaned_state(limit=3)
        self.assertEqual((scan["scanned"], scan["truncated"]), (3, True))

    def test_legacy_vault_meta_is_advised_for_external_vaults_only(self):
        layout = self.external("external")
        meta = self.vault / ".vault-meta"
        (meta / "retrieval").mkdir(parents=True)
        (meta / "retrieval/bm25.json").write_text("{}")
        (meta / "okf-index-ownership.json").write_text("{}")
        (meta / "lint-allowlist.json").write_text("[]")
        before = tree(self.vault)
        report = self.doctor()
        advisory = next(item for item in report["sync"]["advisories"] if item["code"] == "legacy-vault-meta-present")
        self.assertEqual(advisory["entries"], ["okf-index-ownership.json", "retrieval"])
        self.assertIn("unused by this mode", advisory["detail"])
        self.assertIn("may be removed by the owner", advisory["detail"])
        self.assertIn("Advisory legacy-vault-meta-present:", self.run_cli("doctor").stdout)
        self.assertEqual(tree(self.vault), before)
        self.write_config()  # the same vault under obsidian-git: .vault-meta is its state, not leftovers
        layout.marker.unlink()
        self.assertEqual([item["code"] for item in self.doctor()["sync"]["advisories"]], [])

    def test_only_the_user_allowlist_is_not_legacy_state(self):
        self.external("none")
        meta = self.vault / ".vault-meta"
        meta.mkdir()
        (meta / "lint-allowlist.json").write_text("[]")
        (meta / "lint-allowlist.txt").write_text("")
        self.assertEqual(self.doctor()["sync"]["advisories"], [])

    def test_doctor_writes_nothing_in_any_mode(self):
        (self.vault / ".vault-meta/lifecycle").mkdir(parents=True)
        (self.vault / ".vault-meta/okf-index-ownership.json").write_text("{}")
        self.ghost()
        for owner in ("external", "none", None):
            with self.subTest(owner=owner):
                if owner:
                    self.external(owner)
                else:
                    self.write_config()
                    (SL.external_root(self.vault) / SL.MARKER_NAME).unlink(missing_ok=True)
                before = tree(self.vault, self.xdg, self.config.parent)
                self.doctor()
                self.run_cli("doctor")
                self.assertEqual(tree(self.vault, self.xdg, self.config.parent), before)
        self.assertFalse((self.home / ".local").exists())


class LocatorTests(Base):
    def locator(self, owner, marker=True):
        self.write_config(owner)
        if owner in SL.EXTERNAL_OWNERS and marker:
            SL.create_external(self.vault, owner)
        result = subprocess.run(["bash", str(HOOK), "start", "--no-recall-notice"], cwd=self.home, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line for line in result.stdout.splitlines() if line.startswith("Configured Obsidian wiki:")]

    def test_each_owner_gets_its_tail_and_every_variant_keeps_the_classification_phrase(self):
        for owner in ("obsidian-git", "external", "none", None):
            with self.subTest(owner=owner):
                expected = (f"Configured Obsidian wiki: {self.vault}/wiki (OKF v0.3; {LOCATOR_PHRASE}; "
                            f"sync is {TAILS[owner or 'obsidian-git']}).")
                lines = self.locator(owner)
                self.assertEqual(lines, [expected])
                self.assertIn(LOCATOR_PHRASE, lines[0])
                self.assertTrue(lines[0].startswith("Configured Obsidian wiki: "))
                (SL.external_root(self.vault) / SL.MARKER_NAME).unlink(missing_ok=True)

    def test_the_default_line_is_byte_identical_to_the_documented_template(self):
        line = self.locator(None)[0]
        self.assertEqual(line.replace(f"{self.vault}/wiki", "<path>"),
                         "Configured Obsidian wiki: <path> (OKF v0.3; writes are guarded and validated; sync is Obsidian Git-owned).")

    def test_an_external_owner_without_its_layout_still_names_the_owner_and_reports_the_refusal(self):
        self.write_config("external")
        result = subprocess.run(["bash", str(HOOK), "start", "--no-recall-notice"], cwd=self.home, env=self.env, text=True, capture_output=True)
        self.assertIn("sync is externally owned", result.stdout)
        self.assertIn("state-layout-missing", result.stdout)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_the_tool_surface_reference_lists_the_three_tails(self):
        text = " ".join((ROOT / "skills/wiki/references/tool-surface.md").read_text(encoding="utf-8").split())
        for tail in TAILS.values():
            self.assertIn(f"`sync is {tail}`", text)


if __name__ == "__main__":
    unittest.main()
