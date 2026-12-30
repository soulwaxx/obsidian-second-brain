#!/usr/bin/env python3
"""Doctor capability/readiness discovery (schema v1): states, safety, and compatibility.

All vaults and configs are disposable synthetic fixtures.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source  # noqa: E402

CLI_MODULE = load_source("doctor_readiness_cli", str(CLI))

LEGACY_KEYS = {"config", "dependencies", "vault"}
VAULT_KEYS = {"batches"}
NEW_KEYS = {"schemaVersion", "capabilities", "readiness", "autoRecall", "semantic", "connect", "pi", "okfUpgrade", "sync", "retrievalPolicy", "depth"}
OKF_UPGRADE_KEYS = {"declared", "target", "skipped", "ready", "complete", "reason", "pagesScanned", "counts", "informational", "nextActions"}
OKF_BLOCKING = {"statusOutOfVocabulary", "legacySources", "sourcesWithoutResource", "naiveTimestamps", "verifiedMissingByAt", "fallbackOnlyPaths"}
DEPENDENCY_KEYS = {"python", "pythonMinimum", "pythonSupported", "pythonError", "pyyaml", "git"}
CAPABILITIES = ["lexicalSearch", "spanReads", "sectionReads", "evidenceReport", "reviewedWrites", "sourceChecks", "semanticRerank"]
STAGES = ["package", "vaultSelected", "scaffold", "workflow", "pendingContent", "pendingRetrieval"]
ACTION_CODES = {
    "select-python", "install-requirements", "choose-vault", "repair-config", "preview-scaffold",
    "inspect-wiki-path", "inspect-config-path", "preview-configure", "review-config-selection", "inspect-obsidian-settings",
    "install-obsidian-git", "install-git", "set-up-vault-git", "review-derived-state", "finish-wiki-session",
    "inspect-lifecycle-state", "build-index", "inspect-retrieval-cache", "inspect-retrieval-state",
}
FORBIDDEN_TOKENS = {"--apply", "--confirm", "git", "ollama", "--semantic-chunks", "-g", "--global", "--user", "rm", "init"}
IGNORE_LINES = ["/.vault-meta/retrieval/", "/.vault-meta/lifecycle/", "/.vault-meta/okf-index-ownership.json",
                "/.vault-meta/okf-index-ownership.lock", ".obsidian/workspace.json", ".obsidian/workspace-mobile.json"]


def tree_snapshot(*roots: Path) -> dict[str, tuple[str, int]]:
    snapshot = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted([root, *root.rglob("*")]):
            if ".git" in path.relative_to(root).parts:
                continue
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
            snapshot[str(path)] = (digest, info.st_mtime_ns)
    return snapshot


class DoctorReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault ü"
        self.config = self.root / "cfg" / "properties.json"
        self.config.parent.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(self.root / "empty-home")
        env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        env.pop("OBSIDIAN_VAULT_PATH", None)
        for key in list(env):
            if key.startswith("GIT_"):
                env.pop(key)
        self.env = env
        self.outside = self.root / "elsewhere"
        self.outside.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    # -- fixtures -------------------------------------------------------
    def write_config(self, value):
        self.config.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    def scaffold(self):
        (self.vault / "wiki").mkdir(parents=True, exist_ok=True)
        (self.vault / "wiki/index.md").write_text("# Index\n", encoding="utf-8")
        (self.vault / "wiki/coffee.md").write_text("---\ntype: note\n---\n# Coffee\n\nEspresso roasting notes.\n", encoding="utf-8")

    def install_plugin(self, version="2.39.0", enabled=True):
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "manifest.json").write_text(json.dumps({"id": "obsidian-git", "version": version}), encoding="utf-8")
        (self.vault / ".obsidian/community-plugins.json").write_text(json.dumps(["obsidian-git"] if enabled else []), encoding="utf-8")

    def configure(self):
        self.scaffold()
        self.write_config({"vaultPath": str(self.vault), "features": {}})
        self.install_plugin()
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        (self.vault / ".gitignore").write_text("\n".join(IGNORE_LINES) + "\n", encoding="utf-8")

    def build(self):
        result = self.run_cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(CLI), *args], cwd=cwd or self.outside,
                              env=self.env, text=True, capture_output=True)

    def doctor(self, *args):
        result = self.run_cli("doctor", "--json", *args)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        report = json.loads(result.stdout)
        self.assert_contract(report)
        return report

    def doctor_in_process(self, vault=None):
        config, error = CLI_MODULE.load_config(self.config)
        selected = CLI_MODULE.resolve_vault(str(vault) if vault else None, config)
        with mock.patch.dict(os.environ, self.env, clear=True):
            report = CLI_MODULE.doctor(self.config, config, error, selected)
        self.assert_contract(report)
        return report

    # -- shared contract assertions ---------------------------------------
    def assert_contract(self, report):
        expected = LEGACY_KEYS | NEW_KEYS | (VAULT_KEYS if report["vault"] else set())
        self.assertEqual(set(report), expected)
        if report["vault"]:
            self.assertEqual({"unfinished", "unfinishedCount", "unreadable"} - set(report["batches"]), set())
        self.assertEqual(set(report["dependencies"]), DEPENDENCY_KEYS)
        okf = report["okfUpgrade"]
        self.assertEqual(set(okf), OKF_UPGRADE_KEYS)
        self.assertEqual(okf["target"], "0.3")
        self.assertIs(type(okf["ready"]), bool)
        if okf["counts"] is not None:
            self.assertEqual(set(okf["counts"]), OKF_BLOCKING)
            self.assertEqual(set(okf["informational"]), {"unprefixedExtensionKeys", "nonConceptMarkdown", "unresolvedPaths"})
        for action in okf["nextActions"]:  # the read-only okf-upgrade report or plan: an argv, never an apply
            self.assertIn(action["code"], {"okf-upgrade-report", "okf-upgrade-plan"})
            self.assertEqual(action["argv"][0], sys.executable)
            self.assertEqual(Path(action["argv"][1]), ROOT / "scripts/obsidian-second-brain.py")
            self.assertEqual(action["argv"][2:7], ["okf-upgrade", "--vault", report["vault"], "--to", "0.3"])
            self.assertFalse(FORBIDDEN_TOKENS & set(action["argv"]), action)  # never --apply or --confirm
            self.assertFalse(action["manual"] or action["mutates"] or action["requiresReview"], action)
            self.assertTrue((ROOT / action["doc"].split("#")[0]).is_file(), action)
        self.assertEqual(report["schemaVersion"], 2)
        self.assertEqual(sorted(report["capabilities"]), sorted(CAPABILITIES))
        for name, capability in report["capabilities"].items():
            self.assertIn(capability["state"], {"ready", "supported", "stale", "unavailable", "unknown"}, name)
            self.assertEqual(capability["reason"] is None, capability["state"] == "ready", (name, capability))
        readiness = report["readiness"]
        self.assertEqual(set(readiness["diagnostics"]), {"cacheExclusions", "lifecycle", "retrieval"})
        self.assertEqual([stage["name"] for stage in readiness["stages"]], STAGES)
        first = next((stage for stage in readiness["stages"] if stage["status"] != "ok"), None)
        self.assertEqual(readiness["stage"], first["name"] if first else "ready")
        self.assertEqual(readiness["reason"], first["reason"] if first else None)
        workflow = readiness["stages"][3]
        self.assertEqual((workflow["syncOwner"], workflow["appState"]), ("obsidian-git", "not-probed"))
        self.assertEqual(readiness["stages"][0]["root"], str(ROOT))
        self.assertLessEqual(len(readiness["nextActions"]), 3)
        for action in readiness["nextActions"]:
            self.assert_safe_action(action)

    def assert_safe_action(self, action):
        self.assertIn(action["code"], ACTION_CODES)
        self.assertTrue(action["doc"].split("#")[0] and (ROOT / action["doc"].split("#")[0]).is_file(), action)
        argv = action["argv"]
        if argv is None:
            self.assertTrue(action["manual"], action)
            return
        self.assertEqual(argv[0], sys.executable)
        self.assertFalse(FORBIDDEN_TOKENS & set(argv), argv)
        if argv[1] == "-m":
            self.assertEqual(argv[1:5], ["-m", "pip", "install", "-r"])
            self.assertEqual(argv[5:], [str(ROOT / "requirements.txt")])
            self.assertTrue(action["manual"] and action["mutates"] and action["requiresReview"])
        else:
            self.assertTrue(Path(argv[1]).is_relative_to(ROOT / "scripts"), argv)
            self.assertEqual(Path(argv[1]).name, "obsidian-second-brain.py")
            if argv[2] == "build":
                self.assertTrue(action["mutates"] and action["requiresReview"])
            else:
                # Setup suggestions are previews only: never --apply/--confirm.
                self.assertEqual(argv[2:4], ["setup", "--vault"])
                self.assertIn(argv[5:], ([], ["--configure"], ["--configure", "--sync-owner"], ["--configure", "--sync-owner", "obsidian-git"]))
                self.assertEqual(action["code"], "preview-configure" if argv[5:] else "preview-scaffold")
                self.assertFalse(action["mutates"])
                self.assertEqual(action["env"], {"OBSIDIAN_AGENT_CONFIG": str(self.config)})

    def stage(self, report, name):
        return next(stage for stage in report["readiness"]["stages"] if stage["name"] == name)

    def codes(self, report):
        return [action["code"] for action in report["readiness"]["nextActions"]]

    def states(self, report):
        return {name: (cap["state"], cap["reason"]) for name, cap in report["capabilities"].items()}

    # -- selection states ---------------------------------------------------
    def test_missing_config_without_vault(self):
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("vaultSelected", "config-missing-no-vault"))
        self.assertEqual(self.codes(report), ["choose-vault"])
        self.assertEqual(set(self.states(report).values()), {("unavailable", "no-vault")})
        self.assertEqual([s["status"] for s in report["readiness"]["stages"][2:]], ["skipped"] * 4)

    def test_invalid_config_and_null_vault_are_distinct(self):
        self.write_config("{broken")
        invalid = self.run_cli("doctor", "--json")
        self.assertEqual(invalid.returncode, 1)  # unchanged legacy exit status
        report = json.loads(invalid.stdout)
        self.assert_contract(report)
        self.assertEqual(report["readiness"]["reason"], "config-invalid")
        self.assertEqual(self.codes(report), ["repair-config"])
        self.write_config({"vaultPath": None})
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "vault-null")
        self.assertEqual(self.codes(report), ["choose-vault"])

    def test_missing_vault_and_file_vault_are_distinct(self):
        self.write_config({"vaultPath": str(self.vault)})
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("vaultSelected", "vault-missing"))
        self.assertEqual(self.codes(report), ["preview-scaffold"])
        self.assertEqual(report["readiness"]["nextActions"][0]["argv"][2:], ["setup", "--vault", str(self.vault)])
        self.assertEqual(set(self.states(report).values()), {("unavailable", "vault-missing")})
        self.vault.write_text("not a vault")
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "vault-not-directory")

    def test_override_selection_source_and_invalid_config_override(self):
        self.scaffold()
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(self.stage(report, "vaultSelected")["source"], "override")
        self.write_config({"vaultPath": str(self.vault)})
        self.assertEqual(self.stage(self.doctor(), "vaultSelected")["source"], "config")

    def test_config_conflicts_replace_previews_that_setup_would_refuse(self):
        other = self.root / "other"
        other.mkdir()
        self.write_config({"vaultPath": str(other)})
        self.vault.mkdir()
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(report["readiness"]["reason"], "wiki-missing")
        self.assertEqual(self.codes(report), ["review-config-selection"])
        self.write_config("{broken")
        report = json.loads(self.run_cli("doctor", "--json", "--vault", str(self.vault)).stdout)
        self.assert_contract(report)
        self.assertEqual(self.codes(report), ["repair-config"])
        self.scaffold()
        report = json.loads(self.run_cli("doctor", "--json", "--vault", str(self.vault)).stdout)
        states = self.states(report)
        # Write commands and source-check refuse an invalid selected config;
        # reads and evidence-report do not consult it.
        self.assertEqual(states["reviewedWrites"], ("unavailable", "config-invalid"))
        self.assertEqual(states["sourceChecks"], ("unavailable", "config-invalid"))
        self.assertEqual(states["spanReads"], ("ready", None))
        self.assertEqual(states["evidenceReport"], ("ready", None))

    def test_preview_blockers_from_symlinked_config_path_and_obsidian_settings(self):
        self.scaffold()
        self.install_plugin()
        real_cfg = self.root / "real-cfg"
        real_cfg.mkdir()
        linked = self.root / "linked-cfg"
        linked.symlink_to(real_cfg)
        self.config = linked / "properties.json"
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(report["readiness"]["reason"], "config-missing")
        self.assertEqual(self.codes(report), ["inspect-config-path"])
        self.config = real_cfg / "properties.json"
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        self.write_config({"vaultPath": str(self.vault)})
        real_obsidian = self.root / "real-obsidian"
        shutil.move(self.vault / ".obsidian", real_obsidian)
        (self.vault / ".obsidian").write_text("not a directory")
        report = self.doctor()
        self.assertEqual((report["readiness"]["reason"], self.codes(report)), ("obsidian-settings-unsafe", ["inspect-obsidian-settings"]))
        (self.vault / ".obsidian").unlink()
        (self.vault / ".obsidian").symlink_to(real_obsidian)
        report = self.doctor()
        self.assertEqual((report["readiness"]["reason"], self.stage(report, "workflow")["status"]), ("obsidian-settings-unsafe", "unknown"))
        self.assertEqual(self.codes(report), ["inspect-obsidian-settings"])
        (self.vault / "wiki/index.md").unlink()
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "wiki-index-missing")
        self.assertEqual(self.codes(report), ["inspect-obsidian-settings"])

    def test_invalid_config_with_vault_path_is_attributed_to_config(self):
        self.scaffold()
        self.write_config({"vaultPath": str(self.vault), "features": []})
        report = json.loads(self.run_cli("doctor", "--json").stdout)
        self.assert_contract(report)
        self.assertEqual(self.stage(report, "vaultSelected")["source"], "config")
        self.assertEqual(report["readiness"]["reason"], "config-invalid")

    def test_suggested_setup_previews_run_and_write_nothing(self):
        def run_suggestion(report, code):
            action = next(action for action in report["readiness"]["nextActions"] if action["code"] == code)
            env = {**self.env, **action["env"]}
            before = tree_snapshot(self.root)
            result = subprocess.run(action["argv"], cwd=self.outside, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertRegex(result.stdout, r"(?m)^Plan hash: [0-9a-f]{64}$")
            self.assertNotIn("Applied", result.stdout)
            self.assertEqual(tree_snapshot(self.root), before)
        self.write_config({"vaultPath": str(self.vault)})
        run_suggestion(self.doctor(), "preview-scaffold")  # vault-missing
        self.vault.mkdir()
        run_suggestion(self.doctor(), "preview-scaffold")  # wiki-missing
        self.scaffold()
        self.install_plugin()
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "vault-not-git-worktree")
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        run_suggestion(self.doctor(), "preview-configure")

    def test_symlinked_wiki_and_retrieval_cache_are_reported_as_unsafe(self):
        self.configure()
        real_wiki = self.root / "real-wiki"
        shutil.move(self.vault / "wiki", real_wiki)
        (self.vault / "wiki").symlink_to(real_wiki)
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "wiki-unsafe")
        self.assertEqual(self.states(report)["spanReads"], ("unavailable", "wiki-unsafe"))
        (self.vault / "wiki").unlink()
        shutil.move(real_wiki, self.vault / "wiki")
        self.build()
        shutil.move(self.vault / ".vault-meta", self.root / "real-meta")
        (self.vault / ".vault-meta").symlink_to(self.root / "real-meta")
        report = self.doctor()
        self.assertEqual(self.states(report)["lexicalSearch"], ("unavailable", "index-unsafe"))
        (self.root / "real-meta/lifecycle").mkdir()  # lifecycle errors must not mask the unsafe cache
        self.assertEqual(self.states(self.doctor())["lexicalSearch"], ("unavailable", "index-unsafe"))
        self.assertEqual(self.stage(report, "pendingRetrieval")["reason"], "index-unsafe")
        self.assertEqual(CLI_MODULE._next_actions("index-unsafe", self.vault, self.config)[0]["code"], "inspect-retrieval-cache")

    # -- scaffold and workflow states -----------------------------------------
    def test_wiki_missing_then_scaffold_only_keeps_local_markdown_usable(self):
        self.vault.mkdir()
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(report["readiness"]["reason"], "wiki-missing")
        self.assertEqual(self.codes(report), ["preview-scaffold"])
        (self.vault / "wiki").write_text("not a directory")
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(report["readiness"]["reason"], "wiki-not-directory")
        self.assertEqual(self.codes(report), ["inspect-wiki-path"])  # setup would refuse the collision
        self.assertEqual(self.states(report)["spanReads"], ("unavailable", "wiki-not-directory"))
        (self.vault / "wiki").unlink()
        (self.vault / "wiki").mkdir()
        self.assertEqual(self.doctor("--vault", str(self.vault))["readiness"]["reason"], "wiki-index-missing")
        self.scaffold()
        result = self.run_cli("doctor", "--json", "--vault", str(self.vault))
        self.assertEqual(result.returncode, 0)  # not-yet-configured is not an error exit
        report = json.loads(result.stdout)
        # Configuration apply requires the operator-installed plugin, so it comes first.
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("workflow", "obsidian-git-missing"))
        self.assertEqual(self.codes(report), ["install-obsidian-git"])
        self.install_plugin()
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("workflow", "config-missing"))
        self.assertEqual(self.codes(report), ["preview-configure"])
        # Not a Git worktree: a new config needs the user's explicit sync owner, so the preview is a manual step.
        configure = report["readiness"]["nextActions"][0]
        self.assertEqual(configure["argv"][2:], ["setup", "--vault", str(self.vault), "--configure", "--sync-owner"])
        self.assertEqual((configure["manual"], configure["choices"]), (True, ["obsidian-git", "external", "none"]))
        states = self.states(report)
        self.assertEqual(states["spanReads"], ("ready", None))
        self.assertEqual(states["lexicalSearch"], ("unavailable", "index-missing"))
        self.assertEqual(states["reviewedWrites"], ("ready", None))

    def test_workflow_configuration_states(self):
        self.scaffold()
        self.write_config({"vaultPath": str(self.vault), "features": {}})
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "obsidian-git-missing")
        self.assertEqual(self.codes(report), ["install-obsidian-git"])
        self.install_plugin(version="2.38.0")
        self.assertEqual(self.doctor()["readiness"]["reason"], "obsidian-git-incompatible")
        self.install_plugin(enabled=False)
        self.assertEqual(self.doctor()["readiness"]["reason"], "obsidian-git-disabled")
        self.install_plugin()
        self.write_config({"vaultPath": None})
        self.assertEqual(self.doctor("--vault", str(self.vault))["readiness"]["reason"], "config-vault-null")
        other = self.root / "other"
        other.mkdir()
        self.write_config({"vaultPath": str(other)})
        report = self.doctor("--vault", str(self.vault))
        self.assertEqual(report["readiness"]["reason"], "config-selects-other-vault")
        self.assertEqual(self.codes(report), ["review-config-selection"])
        for features in ({}, None):
            self.write_config({"vaultPath": str(self.vault), **({"features": features} if features is not None else {})})
            self.assertEqual(self.doctor()["readiness"]["reason"], "vault-not-git-worktree")
        self.write_config({"vaultPath": str(self.vault)})
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "vault-not-git-worktree")
        self.assertEqual(self.codes(report), ["set-up-vault-git"])
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        report = self.doctor()
        self.assertEqual(report["readiness"]["reason"], "cache-exclusions-ineffective")
        self.assertEqual(self.codes(report), ["preview-configure"])

    def test_symlinked_obsidian_settings_are_unknown(self):
        self.configure()
        real = self.root / "real-obsidian"
        shutil.move(self.vault / ".obsidian", real)
        (self.vault / ".obsidian").symlink_to(real)
        report = self.doctor()
        self.assertEqual(self.stage(report, "workflow")["status"], "unknown")
        self.assertEqual(report["readiness"]["reason"], "obsidian-settings-unsafe")

    def test_configured_ready_and_app_state_is_never_probed(self):
        self.configure()
        self.build()
        report = self.doctor()
        self.assertEqual(report["readiness"]["stage"], "ready")
        self.assertEqual(report["readiness"]["nextActions"], [])
        self.assertEqual(self.states(report)["lexicalSearch"], ("ready", None))
        # App-closed and app-open (workspace/plugin data written by a running app)
        # produce identical readiness: doctor does not probe the app.
        (self.vault / ".obsidian/workspace.json").write_text("{}", encoding="utf-8")
        (self.vault / ".obsidian/plugins/obsidian-git/data.json").write_text('{"autoSaveInterval": 5}', encoding="utf-8")
        opened = self.doctor()
        self.assertEqual((opened["readiness"], opened["capabilities"]), (report["readiness"], report["capabilities"]))

    # -- pending content/retrieval and optional features ----------------------
    def test_pending_content_and_stale_index_are_separate_from_source_truth(self):
        self.configure()
        self.build()
        (self.vault / "wiki/coffee.md").write_text("---\ntype: note\n---\n# Coffee\n\nNew grinder notes.\n", encoding="utf-8")
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("pendingRetrieval", "index-stale"))
        self.assertEqual(self.codes(report), ["build-index"])
        self.assertEqual(self.states(report)["lexicalSearch"], ("unavailable", "index-stale"))
        self.assertEqual(self.states(report)["spanReads"], ("ready", None))
        state_path = self.vault / ".vault-meta/lifecycle/state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": {"wiki/coffee.md": {"changed": True, "captures": {"test": {"tool": "active"}}}}}))
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("pendingContent", "lifecycle-pending"))
        self.assertEqual(self.codes(report), ["finish-wiki-session"])
        self.assertEqual(self.states(report)["lexicalSearch"], ("unavailable", "content-pending"))
        state_path.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": {}, "retrieval": {"token": "t-1", "owner": "o"}}))
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("pendingRetrieval", "retrieval-refresh-pending"))
        self.assertEqual(self.codes(report), ["build-index"])
        state_path.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": {}, "retrieval": {"token": "t-1"}}))
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("pendingRetrieval", "retrieval-state-unknown"))
        self.assertEqual(self.stage(report, "pendingRetrieval")["status"], "unknown")
        self.assertEqual(self.states(report)["lexicalSearch"], ("unknown", "retrieval-state-unknown"))
        state_path.write_text("[]")
        report = self.doctor()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("pendingContent", "lifecycle-state-unreadable"))
        self.assertEqual(self.stage(report, "pendingContent")["status"], "unknown")

    def test_semantic_cache_is_supported_but_never_probed(self):
        self.configure()
        self.build()
        self.assertEqual(self.states(self.doctor())["semanticRerank"], ("unavailable", "semantic-cache-missing"))
        (self.vault / ".vault-meta/retrieval/chunks.json").write_text("{}", encoding="utf-8")
        report = self.doctor()
        self.assertEqual(self.states(report)["semanticRerank"], ("supported", "service-not-probed"))
        self.assertEqual(report["readiness"]["stage"], "ready")
        # Hybrid search fuses with BM25, so a cache alone is not enough.
        (self.vault / "wiki/coffee.md").write_text("---\ntype: note\n---\n# Coffee\n\nChanged.\n", encoding="utf-8")
        self.assertEqual(self.states(self.doctor())["semanticRerank"], ("unavailable", "index-stale"))

    def test_missing_optional_parser_does_not_break_local_search(self):
        self.configure()
        self.build()
        real = importlib.util.find_spec
        with mock.patch("importlib.util.find_spec", lambda name, *a: None if name == "markdown_it" else real(name, *a)):
            report = self.doctor_in_process()
        states = self.states(report)
        self.assertEqual(states["sectionReads"], ("unavailable", "markdown-it-missing"))
        self.assertEqual(states["evidenceReport"], ("unavailable", "markdown-it-missing"))
        self.assertEqual(states["lexicalSearch"], ("ready", None))
        self.assertEqual(states["spanReads"], ("ready", None))
        self.assertEqual(report["readiness"]["stage"], "ready")
        self.assertFalse(report["readiness"]["stages"][0]["optional"]["markdownItPy"])

    def test_missing_required_dependency_and_git(self):
        self.configure()
        self.build()
        real = importlib.util.find_spec
        with mock.patch("importlib.util.find_spec", lambda name, *a: None if name == "yaml" else real(name, *a)):
            report = self.doctor_in_process()
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("package", "pyyaml-missing"))
        self.assertEqual(self.codes(report), ["install-requirements"])
        self.assertEqual(self.states(report)["lexicalSearch"], ("ready", None))
        self.assertEqual(self.states(report)["reviewedWrites"], ("unavailable", "pyyaml-missing"))
        real_which = shutil.which
        with mock.patch("shutil.which", lambda name, *a, **k: None if name == "git" else real_which(name, *a, **k)):
            report = self.doctor_in_process()
        self.assertEqual(report["readiness"]["reason"], "git-missing")
        self.assertEqual(report["capabilities"]["sourceChecks"]["limitations"], ["git-missing"])
        # Setup previews themselves need git, so they are not suggested without it.
        self.write_config({"vaultPath": str(self.vault)})
        with mock.patch("shutil.which", lambda name, *a, **k: None if name == "git" else real_which(name, *a, **k)):
            report = self.doctor_in_process()
        self.assertEqual((report["readiness"]["reason"], self.codes(report)), ("git-missing", ["install-git"]))
        self.configure()
        with mock.patch("shutil.which", lambda name, *a, **k: None if name == "jq" else real_which(name, *a, **k)):
            report = self.doctor_in_process()
        self.assertEqual(report["readiness"]["stage"], "ready")

    # -- safety ---------------------------------------------------------------
    def test_discovery_writes_nothing_and_makes_no_network_requests(self):
        self.configure()
        self.build()
        (self.vault / ".vault-meta/retrieval/chunks.json").write_text("{}", encoding="utf-8")
        before = tree_snapshot(self.vault, self.config.parent)
        for args in (("--json",), (), ("--json", "--vault", str(self.vault))):
            self.assertEqual(self.run_cli("doctor", *args).returncode, 0)

        def refuse(*_args, **_kwargs):
            raise AssertionError("doctor attempted a network connection")
        with mock.patch.object(socket, "socket", refuse), mock.patch.object(socket, "create_connection", refuse):
            report = self.doctor_in_process()
        self.assertEqual(report["capabilities"]["semanticRerank"]["state"], "supported")
        self.assertEqual(tree_snapshot(self.vault, self.config.parent), before)

    def test_mcp_semantic_details_preserve_coverage_without_cli_commands(self):
        self.configure()
        self.build()
        (self.vault / ".vault-meta/retrieval/chunks.json").write_text("{}", encoding="utf-8")
        for coverage in (None, {"indexed": 1, "total": 2, "stale": 1, "missing": 0}):
            with self.subTest(coverage=coverage), mock.patch.object(CLI_MODULE.RETRIEVAL_MODULE, "semantic_cache_coverage", return_value=coverage):
                report = CLI_MODULE.doctor(self.config, {"vaultPath": str(self.vault)}, None, self.vault, client="mcp-all")
            semantic = report["capabilities"]["semanticRerank"]
            self.assertEqual(semantic["coverage"], coverage)
            self.assertNotIn("build --semantic-chunks", semantic["detail"])
            self.assertNotIn("--hybrid", semantic["detail"])
            self.assertNotIn("commands", semantic)
            self.assertIn("retrieval", report["readiness"]["diagnostics"])

    # -- compatibility and presentation --------------------------------------
    def test_legacy_output_and_human_lines_are_preserved(self):
        self.configure()
        self.build()
        report = self.doctor()
        self.assertEqual(report["config"], {"path": str(self.config), "valid": True, "exists": True, "error": None})
        self.assertEqual(report["vault"], str(self.vault))
        self.assertNotIn("vaultExists", report)
        self.assertNotIn("wikiExists", report)
        self.assertEqual(report["readiness"]["diagnostics"]["retrieval"]["freshness"], "current-by-hash")
        self.assertEqual(report["readiness"]["diagnostics"]["lifecycle"], {"pending": False, "count": 0, "state": "clean"})
        human = self.run_cli("doctor")
        self.assertEqual(human.returncode, 0, human.stderr)
        lines = human.stdout.splitlines()
        self.assertEqual([line.split(":")[0] for line in lines[:5]], ["Vault", "Config", "Retrieval", "Lifecycle", "Cache exclusions"])
        self.assertEqual(lines[5], "Stage: ready")
        self.assertEqual([line.split(":")[0] for line in lines[6:13]], [f"Capability {name}" for name in CAPABILITIES])
        self.assertEqual(len(lines), 13)
        (self.vault / "wiki/coffee.md").write_text("---\ntype: note\n---\n# Coffee\n\nChanged.\n", encoding="utf-8")
        lines = self.run_cli("doctor").stdout.splitlines()
        self.assertEqual(lines[5], "Stage: pendingRetrieval (index-stale)")
        self.assertTrue(lines[13].startswith("Next: Rebuild the derived BM25 cache") and lines[13].endswith("[writes, review first]"))
        self.assertIn("build --vault '" + str(self.vault) + "'", lines[14])

    # -- OKF 0.3 upgrade readiness (#100 b) ---------------------------------
    def write_okf_vault(self, version='"0.2"'):
        wiki = self.vault / "wiki"
        (wiki / "sub").mkdir(parents=True, exist_ok=True)
        (wiki / "index.md").write_text(f"---\nokf_version: {version}\n---\n# Index\n", encoding="utf-8")
        (wiki / "tables").mkdir(exist_ok=True)
        (wiki / "tables/customers.md").write_text("---\ntype: table\nstatus: stable\n---\nBody\n", encoding="utf-8")
        (wiki / "README.md").write_text("# Not a concept\n", encoding="utf-8")
        (wiki / "sub/status.md").write_text("---\ntype: note\nstatus: active\nlast_updated: 2026-01-01\n---\nBody\n", encoding="utf-8")
        (wiki / "sub/status2.md").write_text("---\ntype: note\nstatus: historical\nx-osb-kept: 1\n---\nBody\n", encoding="utf-8")
        (wiki / "sub/page.md").write_text(
            "---\ntype: note\n"
            "resource: tables/customers.md\n"
            "sources:\n  - '[old](./status.md)'\n  - id: noresource\n  - id: capture\n    resource: .raw/agent-captures/0123abcd\n"
            "generated: { by: agent, at: 2026-06-20T22:53:05 }\n"
            "verified:\n  - { by: \"human:ana\" }\n  - { by: \"process:nightly\", at: \"2026-06-26T02:00:00Z\" }\n"
            "---\nBody\n", encoding="utf-8")

    def test_retrieval_policy_is_counted_without_naming_pages(self):
        self.configure()
        self.build()
        clean = self.doctor()["retrievalPolicy"]
        self.assertEqual(clean, {"complete": True, "pages": {"no-recall": 0, "no-search": 0, "withdrawn": 0}, "notUnderstood": 0, "excludedInSemanticCache": 0})
        self.assertNotIn("Retrieval policy:", self.run_cli("doctor").stdout)
        for name, value in (("one", "no-recall"), ("two", "no-search"), ("secretname", "withdrawn"), ("typo", "withdrwan"), ("undone", None)):
            (self.vault / f"wiki/{name}.md").write_text(f"---\ntype: note\nx-osb-retrieval: {value}\n---\nBody\n" if value else "---\n# x-osb-retrieval: withdrawn\n---\nBody\n", encoding="utf-8")
        state = self.vault / ".vault-meta/lifecycle/state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        pending = {f"wiki/{name}.md": {} for name in ("coffee", "secretname", "gone")}
        state.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": pending}), encoding="utf-8")
        report = self.doctor()
        self.assertEqual(report["retrievalPolicy"]["pages"], {"no-recall": 1, "no-search": 1, "withdrawn": 2})
        self.assertEqual(report["retrievalPolicy"]["notUnderstood"], 1)
        self.assertEqual(report["readiness"]["diagnostics"]["lifecycle"]["count"], 3)
        self.assertEqual(report["readiness"]["diagnostics"]["lifecycle"]["paths"], ["wiki/coffee.md", "wiki/gone.md"])
        self.assertNotIn("secretname", json.dumps(report))
        self.assertIn("Retrieval policy: 1 no-recall, 1 no-search, 2 withdrawn, 1 of them with a value that was not understood", self.run_cli("doctor").stdout)

    def test_okf_upgrade_reports_blocking_and_informational_counts(self):
        self.configure()
        self.write_okf_vault()
        before = tree_snapshot(self.vault, self.config.parent)
        report = self.doctor()
        okf = report["okfUpgrade"]
        self.assertEqual((okf["declared"], okf["ready"], okf["complete"], okf["reason"]), ("0.2", False, True, None))
        self.assertEqual(okf["pagesScanned"], 6)
        self.assertEqual(okf["counts"], {"statusOutOfVocabulary": 2, "legacySources": 1, "sourcesWithoutResource": 1, "naiveTimestamps": 1,
                                         "verifiedMissingByAt": 1, "fallbackOnlyPaths": 1})
        # Only `last_updated` is unprefixed (x-osb-kept is prefixed); README.md is the one non-concept file.
        self.assertEqual(okf["informational"], {"unprefixedExtensionKeys": 1, "nonConceptMarkdown": 1, "unresolvedPaths": 0})
        self.assertEqual([action["code"] for action in okf["nextActions"]], ["okf-upgrade-report"])
        self.assertIn(f"okf-upgrade --vault {self.vault}", okf["nextActions"][0]["summary"].replace("'", ""))
        # No extra flag: `okf-upgrade --vault V --to 0.3` is itself the read-only report (#86 A1, choice 4).
        self.assertEqual(okf["nextActions"][0]["argv"][7:], [])
        self.assertNotIn("--report", okf["nextActions"][0]["summary"])
        self.assertNotIn("planned", okf["nextActions"][0]["summary"].lower())
        human = self.run_cli("doctor").stdout
        self.assertIn("OKF upgrade: declared 0.2, not ready for 0.3 (2 status outside draft/stable/deprecated, 1 legacy string sources", human)
        self.assertEqual(tree_snapshot(self.vault, self.config.parent), before)  # read-only

    def test_okf_upgrade_is_ready_when_nothing_blocks_and_stays_quiet(self):
        self.configure()
        self.write_okf_vault()
        wiki = self.vault / "wiki"
        (wiki / "sub/status.md").write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: /tables/customers.md\nrelated: [a]\n---\nBody\n", encoding="utf-8")
        (wiki / "sub/status2.md").unlink()
        (wiki / "sub/page.md").write_text(
            "---\ntype: note\nresource: ../tables/customers.md\n"
            "sources:\n  - id: capture\n    resource: .raw/agent-captures/0123abcd\n"
            "generated: { by: agent, at: 2026-06-20T22:53:05Z }\nverified: { by: \"human:ana\", at: 2026-06-21 }\n---\nBody\n", encoding="utf-8")
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["ready"], okf["declared"], set(okf["counts"].values())), (True, "0.2", {0}))
        self.assertEqual(okf["informational"]["unprefixedExtensionKeys"], 1)  # informational: never blocks
        self.assertEqual([action["code"] for action in okf["nextActions"]], ["okf-upgrade-plan"])
        self.assertEqual(okf["nextActions"][0]["argv"][7:], ["--plan", "--steps", "version"])  # the version bump, read-only
        self.assertEqual(okf["nextActions"][0]["env"], {"OBSIDIAN_AGENT_CONFIG": str(self.config)})
        self.assertNotIn("OKF upgrade:", self.run_cli("doctor").stdout)

    def test_okf_upgrade_with_declared_target_and_no_findings_has_no_action(self):
        self.configure()
        self.write_okf_vault('"0.3"')
        (self.vault / "wiki/sub/status.md").unlink()
        (self.vault / "wiki/sub/status2.md").unlink()
        (self.vault / "wiki/sub/page.md").unlink()
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["declared"], okf["ready"], okf["nextActions"]), ("0.3", True, []))

    def test_okf_upgrade_without_a_wiki_or_vault_reports_unavailable(self):
        for report in (self.doctor(), self.doctor("--vault", str(self.vault))):
            okf = report["okfUpgrade"]
            self.assertEqual((okf["ready"], okf["counts"], okf["reason"], okf["nextActions"]), (False, None, "wiki-unavailable", []))

    def test_okf_upgrade_scan_deadline_gives_no_verdict(self):
        self.configure()
        self.write_okf_vault()
        lint = load_source("doctor_readiness_lint", str(ROOT / "skills/wiki/scripts/okf_mw/lint.py"))
        partial = lint.okf_upgrade_readiness(self.vault, deadline=-1)
        self.assertEqual((partial["ready"], partial["complete"], partial["reason"], partial["pagesScanned"]), (False, False, "scan-deadline", 0))

    def test_okf_upgrade_partial_scan_is_labelled_in_the_human_line(self):
        self.configure()
        self.write_okf_vault()
        lint = load_source("doctor_readiness_lint_partial", str(ROOT / "skills/wiki/scripts/okf_mw/lint.py"))
        state = {"skipped": False, "nextActions": [], **lint.okf_upgrade_readiness(self.vault, deadline=-1)}
        self.assertEqual(CLI_MODULE.okf_upgrade_line(state),
                         "OKF upgrade: declared 0.2, not ready for 0.3 (partial scan, complete: false, 0 pages scanned)")
        state["counts"] = dict(state["counts"], statusOutOfVocabulary=2)
        self.assertIn("(partial scan, complete: false, 0 pages scanned; counts so far: 2 status outside draft/stable/deprecated)",
                      CLI_MODULE.okf_upgrade_line(state))

    def test_okf_upgrade_resolves_paths_before_treating_them_as_descriptors(self):
        self.configure()
        wiki = self.vault / "wiki"
        (wiki / "sources").mkdir()
        (wiki / "sub").mkdir()
        (wiki / "index.md").write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
        (wiki / "sources/My Source.md").write_text("---\ntype: source\n---\nBody\n", encoding="utf-8")
        (wiki / "sources/Root Only.md").write_text("---\ntype: source\n---\nBody\n", encoding="utf-8")
        (wiki / "sub/page.md").write_text(
            "---\ntype: note\nresource: all queries here\nsources:\n"
            "  - id: spaced\n    resource: ../sources/My Source.md\n"           # resolves: a path, not a descriptor
            "  - id: root-only\n    resource: sources/Root Only.md\n"            # resolves only from the root under 0.2
            "  - id: directory\n    resource: ../sources\n"                     # an existing directory resolves (§6.1)
            "  - id: scope\n    resource: all queries in BigQuery project X\n"   # a descriptor, not a path
            "  - id: capture\n    resource: .raw/agent-captures/0123abcd\n"
            "---\nBody\n", encoding="utf-8")
        (wiki / "sub/missing.md").write_text(
            "---\ntype: note\nsuperseded_by: ../gone.md\ncomputation: nowhere/run.md\n---\nBody\n", encoding="utf-8")
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual(okf["counts"]["fallbackOnlyPaths"], 1)
        # Unresolved under both rules and not a `sources[].resource` descriptor: the top-level `resource`
        # and the two other fields. Informational: `ready` is decided by the blocking counts alone.
        self.assertEqual(okf["informational"]["unresolvedPaths"], 3)
        self.assertIn("3 unresolved path field(s) would become dead links", self.run_cli("doctor").stdout)
        (wiki / "sub/page.md").unlink()
        (wiki / "sub/missing.md").unlink()
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["ready"], okf["counts"]["fallbackOnlyPaths"], okf["informational"]["unresolvedPaths"]), (True, 0, 0))

    def test_okf_upgrade_unresolved_paths_are_not_new_once_0_3_is_declared(self):
        self.configure()
        self.write_okf_vault('"0.3"')
        (self.vault / "wiki/sub/page.md").write_text("---\ntype: note\nsuperseded_by: ../gone.md\n---\nBody\n", encoding="utf-8")
        for name in ("status.md", "status2.md"):
            (self.vault / "wiki/sub" / name).unlink()
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["ready"], okf["informational"]["unresolvedPaths"]), (True, 1))
        self.assertNotIn("OKF upgrade:", self.run_cli("doctor").stdout)  # already a lint dead link, nothing new

    def test_okf_upgrade_scan_can_be_skipped_for_latency_sensitive_callers(self):
        self.configure()
        self.write_okf_vault()
        before = tree_snapshot(self.vault, self.config.parent)
        okf = self.doctor("--skip-okf-upgrade")["okfUpgrade"]
        self.assertEqual(okf, {"declared": None, "target": "0.3", "skipped": True, "ready": False, "complete": False, "reason": "skipped",
                               "pagesScanned": 0, "counts": None, "informational": None, "nextActions": []})
        self.assertNotIn("OKF upgrade:", self.run_cli("doctor", "--skip-okf-upgrade").stdout)
        self.assertFalse(self.doctor()["okfUpgrade"]["skipped"])  # the default still scans
        self.assertEqual(tree_snapshot(self.vault, self.config.parent), before)
        refused = self.run_cli("search", "coffee", "--skip-okf-upgrade")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--skip-okf-upgrade requires doctor", refused.stderr)

    def test_upgrade_labels_come_from_one_source_for_doctor_and_okf_upgrade(self):
        upgrade = load_source("doctor_readiness_upgrade", str(ROOT / "scripts/okf_upgrade.py"))
        lint = CLI_MODULE.okf_lint()
        self.assertEqual(set(lint.UPGRADE_BLOCKING_LABELS), OKF_BLOCKING)
        self.assertEqual(upgrade.LABELS, {**lint.UPGRADE_BLOCKING_LABELS, **lint.UPGRADE_INFORMATIONAL_LABELS})
        # The published wording, in report order: scripts may match on it.
        self.assertEqual(list(upgrade.LABELS.values()), [
            "status outside draft/stable/deprecated", "legacy string sources", "sources without resource",
            "timestamps without an offset", "verified entries missing by/at", "fallback-only paths",
            "unprefixed extension keys", "non-concept .md files", "unresolved path fields"])
        # One vault with a finding in every blocking category: both commands print the same words.
        self.configure()
        (self.vault / "wiki/index.md").write_text('---\nokf_version: "0.2"\n---\n# Index\n', encoding="utf-8")
        (self.vault / "wiki/sub").mkdir()
        (self.vault / "wiki/target.md").write_text("---\ntype: note\n---\n", encoding="utf-8")
        for name, field in (("status", "status: old"), ("legacy", "sources:\n  - plain"), ("bare", "sources:\n  - title: T"),
                            ("naive", "stale_after: 2030-01-01T10:00:00"), ("verified", "verified:\n  - by: me"),
                            ("fallback", "superseded_by: target.md")):
            (self.vault / f"wiki/sub/{name}.md").write_text(f"---\ntype: note\n{field}\n---\n", encoding="utf-8")
        counts = self.doctor()["okfUpgrade"]["counts"]
        self.assertTrue(all(counts.values()), counts)
        line = next(item for item in self.run_cli("doctor").stdout.splitlines() if item.startswith("OKF upgrade:"))
        report = self.run_cli("okf-upgrade", "--vault", str(self.vault), "--to", "0.3").stdout
        for key, label in lint.UPGRADE_BLOCKING_LABELS.items():
            self.assertIn(f"{counts[key]} {label}", line)
            self.assertRegex(report, rf"blocking +{counts[key]} {label}")

    def test_quick_leaves_out_only_the_checks_that_read_every_page(self):
        self.configure()
        self.write_okf_vault()
        (self.vault / "wiki/hidden.md").write_text("---\ntype: note\nx-osb-retrieval: no-search\n---\nHidden\n", encoding="utf-8")
        self.build()
        before = tree_snapshot(self.vault, self.config.parent)
        full, quick = self.doctor(), self.doctor("--quick")
        self.assertEqual(full["depth"], {"level": "full", "freshness": "content-hash", "skipped": []})
        self.assertEqual(quick["depth"], {"level": "quick", "freshness": "file-fingerprint",
                                          "skipped": ["okfUpgrade", "retrievalPolicy", "semanticCoverage"]})
        self.assertEqual(self.doctor("--skip-okf-upgrade")["depth"]["skipped"], ["okfUpgrade"])
        self.assertEqual(full["readiness"]["diagnostics"]["retrieval"].pop("freshness"), "current-by-hash")
        self.assertEqual(quick["readiness"]["diagnostics"]["retrieval"].pop("freshness"), "current-by-stat")
        self.assertTrue(full["retrievalPolicy"]["complete"])
        self.assertEqual(full["retrievalPolicy"]["pages"]["no-search"], 1)
        self.assertFalse(quick["retrievalPolicy"]["complete"])
        self.assertTrue(quick["okfUpgrade"]["skipped"])
        for section in ("depth", "okfUpgrade", "retrievalPolicy"):
            full.pop(section), quick.pop(section)
        self.assertEqual(quick, full)
        self.assertIn("Depth: quick; not checked:", self.run_cli("doctor", "--quick").stdout)
        self.assertNotIn("Depth:", self.run_cli("doctor").stdout)
        self.assertEqual(tree_snapshot(self.vault, self.config.parent), before)
        refused = self.run_cli("search", "coffee", "--quick")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--quick requires doctor", refused.stderr)

    def test_quick_opens_no_unchanged_page_and_still_reports_a_stale_index(self):
        self.configure()
        self.build()
        page = self.vault / "wiki/coffee.md"
        config, error = CLI_MODULE.load_config(self.config)
        opened = []
        read_source = CLI_MODULE.INDEX_MODULE.bm25_sources.read_source
        def record(root, relative, *args, **kwargs):
            opened.append(relative)
            return read_source(root, relative, *args, **kwargs)
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(CLI_MODULE.INDEX_MODULE.bm25_sources, "read_source", side_effect=record):
            CLI_MODULE.doctor(self.config, config, error, self.vault, quick=True)
            self.assertEqual(opened, [])
            CLI_MODULE.doctor(self.config, config, error, self.vault)
            self.assertIn("wiki/coffee.md", opened)
        page.write_text(page.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")
        quick = self.doctor("--quick")
        self.assertEqual(quick["readiness"]["reason"], "index-stale")
        self.assertEqual(quick["readiness"], self.doctor()["readiness"])
        # The documented limit: a change that keeps size and times is seen only by the full report.
        self.build()
        info, text = page.stat(), page.read_text(encoding="utf-8")
        index = CLI_MODULE.INDEX_MODULE.load_index(self.vault / ".vault-meta/retrieval/bm25.json")
        page.write_text(text.replace("Changed.", "Altered."), encoding="utf-8")
        os.utime(page, ns=(info.st_atime_ns, info.st_mtime_ns))
        index["sourceStats"] = CLI_MODULE.INDEX_MODULE.bm25_sources.scan(self.vault, CLI_MODULE.INDEX_MODULE.RESERVED)
        self.assertEqual(CLI_MODULE.INDEX_MODULE.source_freshness(self.vault, index), "current-by-stat")
        self.assertEqual(CLI_MODULE.INDEX_MODULE.source_freshness(self.vault, index, deep=True), "stale")

    def test_pi_tool_exposure_is_diagnostic_only(self):
        self.configure()
        self.build()
        for extra, exposure, error in (
            ({}, "direct", None),
            ({"pi": None}, "direct", None),
            ({"pi": {"toolExposure": "direct"}}, "direct", None),
            ({"pi": {"toolExposure": "codemode"}}, "codemode", None),
            ({"pi": {"toolExposure": "deferred"}}, "deferred", None),
            ({"pi": []}, "direct", "pi must be an object"),
            ({"pi": {"toolExposure": None}}, "direct", "pi.toolExposure must be"),
            ({"pi": {"toolExposure": {"wiki_search": "direct"}}}, "direct", "pi.toolExposure must be"),
            ({"pi": {"toolExposure": "deferred", "skillExposure": "reduced"}}, "deferred", None),
            ({"pi": {"toolExposure": "deferred", "skillExposure": "none"}}, "deferred", "pi.skillExposure must be"),
            ({"pi": {"toolExposure": None, "skillExposure": ["wiki"]}}, "direct", "pi.skillExposure must be"),
        ):
            with self.subTest(extra=extra):
                self.write_config({"vaultPath": str(self.vault), **extra})
                report = self.doctor_in_process()
                self.assertTrue(report["config"]["valid"])
                self.assertEqual(report["capabilities"]["reviewedWrites"]["state"], "ready")
                self.assertEqual(report["pi"]["toolExposure"], exposure)
                self.assertEqual(report["pi"]["valid"], error is None)
                self.assertEqual(report["pi"]["skillExposure"], "reduced" if "reduced" in str(extra) else "all")
                if error:
                    self.assertIn(error, report["pi"]["error"])
                else:
                    self.assertIsNone(report["pi"]["error"])
        human = self.run_cli("doctor")
        self.assertEqual(human.returncode, 0)
        self.assertIn("Pi tool exposure: direct", human.stdout)
        self.assertIn("pi.toolExposure must be", human.stderr)

    def test_pi_doctor_bridge_passes_readiness_through(self):
        self.configure()
        bridge = load_source("doctor_readiness_bridge", str(ROOT / "scripts/pi_wiki_tools.py"))
        with mock.patch.dict(os.environ, self.env, clear=True):
            result = bridge.run("doctor", {})
        self.assertTrue(result["ok"])
        self.assert_contract(result["payload"])
        self.assertEqual(result["payload"]["readiness"]["reason"], "index-missing")


if __name__ == "__main__":
    unittest.main()
