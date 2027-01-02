#!/usr/bin/env python3
"""The package `setup` command is a reviewed route to bootstrap-vault.py.

Plans and hashes must agree with a direct bootstrap invocation for the same
inputs; refusals, stale approvals, and owner data handling are unchanged.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CLI = SCRIPTS / "obsidian-second-brain.py"
BOOTSTRAP = SCRIPTS / "bootstrap-vault.py"
LAUNCHER = SCRIPTS / "obsidian-second-brain.mjs"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source  # noqa: E402
import config_contract  # noqa: E402

PAGE = "---\ntype: note\n---\n\n# Alpha\n"


def is_locked(path: Path) -> bool:
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def tree_snapshot(*roots: Path) -> dict[str, tuple[str, int]]:
    snapshot = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted([root, *root.rglob("*")]):
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
            snapshot[str(path)] = (digest, info.st_mtime_ns)
    return snapshot


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault ü space"
        self.config = self.root / "config ü" / "properties.json"
        self.outside = self.root / "caller cwd"
        self.outside.mkdir()
        env = os.environ.copy()
        env.update({"HOME": str(self.root / "home"), "OBSIDIAN_AGENT_CONFIG": str(self.config),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        env.pop("OBSIDIAN_VAULT_PATH", None)
        self.env = env

    def tearDown(self):
        self.temp.cleanup()

    # -- helpers -------------------------------------------------------------
    def call(self, argv, cwd=None):
        return subprocess.run(argv, cwd=cwd or self.outside, env=self.env, text=True, capture_output=True)

    def with_owner(self, args):
        """A reviewed configure that creates a new config needs an explicit --sync-owner (obsidian-git changes nothing)."""
        if "--configure" in args and "--sync-owner" not in args and not self.config.exists():
            return (*args, "--sync-owner", "obsidian-git")
        return args

    def direct(self, *args, vault=None):
        return self.call([sys.executable, str(BOOTSTRAP), "--vault", str(vault or self.vault), *self.with_owner(args)])

    def setup_cli(self, *args, vault=None, json_output=True):
        return self.call([sys.executable, str(CLI), "setup", "--vault", str(vault or self.vault), *self.with_owner(args),
                         *(["--json"] if json_output else [])])

    def write_config(self, value):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")

    def install_plugin(self, settings=None):
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "manifest.json").write_text(json.dumps({"id": "obsidian-git", "version": "2.39.0"}), encoding="utf-8")
        (self.vault / ".obsidian/community-plugins.json").write_text('["obsidian-git", "other-plugin"]', encoding="utf-8")
        if settings is not None:
            (plugin / "data.json").write_text(json.dumps(settings), encoding="utf-8")
        return plugin / "data.json"

    def assert_parity(self, *args, vault=None):
        """Both routes agree on the plan/hash or on the refusal; neither writes."""
        roots = (self.vault, self.config.parent)
        before = tree_snapshot(*roots)
        direct = self.direct(*args, vault=vault)
        routed = self.setup_cli(*args, vault=vault)
        self.assertEqual(tree_snapshot(*roots), before, "previews and refusals must not write")
        if direct.returncode == 0:
            self.assertEqual(routed.returncode, 0, routed.stdout + routed.stderr)
            expected = json.loads(direct.stdout)
            output = json.loads(routed.stdout)
            self.assertEqual(output["planHash"], expected.pop("planHash"))
            self.assertEqual(output["plan"], expected)
            self.assertEqual((output["operation"], output["mode"], output["applied"]), ("setup", "preview", False))
            self.assertEqual(output["phase"], "configure" if "--configure" in args else "scaffold")
            return output
        self.assertEqual((direct.returncode, routed.returncode), (1, 1), routed.stdout + routed.stderr)
        error = json.loads(routed.stdout)
        self.assertEqual(error["code"], "setup-refused")
        self.assertEqual(direct.stderr.strip(), f"bootstrap-vault: {error['error']}".strip())
        return error

    def apply(self, output, *args):
        result = self.setup_cli(*args, "--apply", "--confirm", output["planHash"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        applied = json.loads(result.stdout)
        self.assertEqual((applied["mode"], applied["applied"], applied["planHash"]), ("apply", True, output["planHash"]))
        return applied

    # -- parity across the bootstrap scenarios -----------------------------
    def test_new_vault_scaffold_parity_apply_and_repeat_noop(self):
        preview = self.assert_parity()
        self.assertFalse(self.vault.exists())
        self.assertIn(str(self.vault), preview["plan"]["directories"])
        applied = self.apply(preview)
        self.assertEqual(applied["plan"], preview["plan"])
        self.assertTrue((self.vault / "wiki/quickstart.md").is_file())
        self.assertTrue((self.vault / "wiki/index.md").is_file())
        self.assertFalse(self.config.exists(), "scaffold never creates the integration config")
        self.assertFalse((self.vault / ".git").exists(), "setup never initializes Git")
        # Readiness reflects the post-apply state; the next step is never executed.
        self.assertEqual((applied["readiness"]["stage"], applied["readiness"]["reason"]), ("workflow", "obsidian-git-missing"))
        self.assertEqual([action["code"] for action in applied["nextActions"]], ["install-obsidian-git"])
        repeat = self.assert_parity()
        self.assertEqual((repeat["plan"]["directories"], repeat["plan"]["writes"]), ([], []))
        before = tree_snapshot(self.vault)
        self.apply(repeat)
        self.assertEqual({k: v[0] for k, v in tree_snapshot(self.vault).items()}, {k: v[0] for k, v in before.items()})

    def test_existing_vault_scaffold_only_preserves_notes_and_config(self):
        (self.vault / "wiki").mkdir(parents=True)
        note = self.vault / "wiki/coffee.md"
        note.write_text("---\ntype: note\n---\n# Coffee\n", encoding="utf-8")
        self.write_config({"vaultPath": str(self.vault), "custom": {"keep": 1}})
        config_bytes = self.config.read_bytes()
        preview = self.assert_parity()
        applied = self.apply(preview)
        self.assertEqual(note.read_text(encoding="utf-8"), "---\ntype: note\n---\n# Coffee\n")
        self.assertEqual(self.config.read_bytes(), config_bytes, "scaffold-only preserves existing config")
        self.assertIn("(./coffee.md)", (self.vault / "wiki/index.md").read_text(encoding="utf-8"))
        self.install_plugin()
        after_plugin = json.loads(self.setup_cli().stdout)
        self.assertEqual(after_plugin["readiness"]["reason"], "vault-not-git-worktree")
        configure = after_plugin["nextActions"][0]
        self.assertEqual(configure["code"], "set-up-vault-git")
        self.assertEqual(applied["phase"], "scaffold")

    def test_relative_vault_resolves_from_caller_cwd_like_bootstrap(self):
        self.vault.mkdir()
        relative = os.path.relpath(self.vault, self.outside)
        self.assertEqual(self.assert_parity(vault=relative)["plan"]["vault"], str(self.vault))

    def test_vault_override_environment_is_not_consulted(self):
        other = self.root / "other vault"
        (other / "wiki").mkdir(parents=True)
        self.vault.mkdir()
        self.env["OBSIDIAN_VAULT_PATH"] = str(other)
        before = tree_snapshot(other)
        output = self.assert_parity()
        self.assertEqual(output["plan"]["vault"], str(self.vault))
        self.assertEqual(output["readiness"]["reason"], "wiki-missing")
        self.assertEqual(output["nextActions"][0]["argv"][2:], ["setup", "--vault", str(self.vault)])
        self.apply(output)
        self.assertTrue((self.vault / "wiki/index.md").is_file())
        self.assertEqual(tree_snapshot(other), before)

    def test_null_selection_configure_parity_and_apply(self):
        self.vault.mkdir()
        auto_recall = {"enabled": True, "maxResults": 2, "tokenBudget": 400}
        self.write_config({"vaultPath": None, "custom": 1, "features": {"mystery": 7, "autoRecall": auto_recall}})
        settings = self.install_plugin({"unknown": "kept", "autoSaveInterval": 12, "autoPullInterval": 3,
                                        "disablePush": True, "squashCommitsBeforePush": True})
        scaffold = self.assert_parity()
        self.assertEqual(scaffold["plan"]["configDifferences"], {})
        preview = self.assert_parity("--configure")
        plan = preview["plan"]
        self.assertTrue(plan["pluginReady"])
        self.assertEqual(plan["configDifferences"]["vaultPath"], {"from": None, "to": str(self.vault)})
        serialized = json.dumps(preview)
        self.assertNotIn("mystery", serialized)
        self.assertNotIn('"unknown"', serialized)
        self.apply(preview, "--configure")
        config = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual((config["vaultPath"], config["features"], config["custom"]),
                         (str(self.vault), {"mystery": 7, "autoRecall": auto_recall}, 1),
                         "reviewed configure preserves the user's autoRecall setting")
        profile = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual((profile["unknown"], profile["autoSaveInterval"], profile["autoPullInterval"], profile["disablePush"]),
                         ("kept", 12, 3, True), "schedules and disabled-push intent are preserved")
        self.assertIs(profile["squashCommitsBeforePush"], True)
        self.assertEqual(json.loads((self.vault / ".obsidian/community-plugins.json").read_text()), ["obsidian-git", "other-plugin"])
        self.assertFalse((self.vault / ".git").exists(), "configure never initializes Git")
        self.assertFalse((self.vault / "wiki").exists(), "configure never scaffolds pages")
        repeat = self.assert_parity("--configure")
        self.assertEqual(repeat["plan"]["writes"], [])

    def test_existing_profile_disappearing_after_read_is_not_seeded(self):
        self.vault.mkdir()
        settings = self.install_plugin({"owner": "preserve"})
        bootstrap = load_source("osb_profile_race_bootstrap", str(BOOTSTRAP))
        real_read = Path.read_text

        def disappear_after_read(path, *args, **kwargs):
            value = real_read(path, *args, **kwargs)
            if path == settings:
                path.unlink()
            return value

        with mock.patch.object(Path, "read_text", disappear_after_read):
            plan = bootstrap.plan_for(self.vault, self.config, configure=True)
        self.assertFalse(settings.exists())
        self.assertFalse(any(item["path"] == str(settings) for item in plan["writes"]))
        self.assertEqual(plan["profileDiffs"], {})

    def test_configure_in_git_vault_performs_no_git_writes(self):
        self.vault.mkdir()
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
        self.install_plugin()
        git_dir = tree_snapshot(self.vault / ".git")
        preview = self.assert_parity("--configure")
        self.apply(preview, "--configure")
        self.assertNotIn("features", json.loads(self.config.read_text(encoding="utf-8")))
        self.assertEqual(tree_snapshot(self.vault / ".git"), git_dir, "no staging, commit, or Git config writes")
        status = subprocess.run(["git", "-C", str(self.vault), "status", "--porcelain"], text=True,
                                capture_output=True, check=True, env=self.env).stdout
        self.assertNotIn("A ", status)
        self.assertIn("/.vault-meta/retrieval/", (self.vault / ".gitignore").read_text(encoding="utf-8"))

    def test_configure_apply_requires_enabled_obsidian_git(self):
        self.vault.mkdir()
        preview = self.assert_parity("--configure")
        self.assertFalse(preview["plan"]["pluginReady"])
        result = self.setup_cli("--configure", "--apply", "--confirm", preview["planHash"])
        self.assertEqual(result.returncode, 1)
        error = json.loads(result.stdout)
        self.assertEqual(error["code"], "setup-refused")
        self.assertIn("requires Obsidian Git", error["error"])
        self.assertFalse(self.config.exists())
        self.assertFalse((self.vault / ".gitignore").exists())

    def test_refusals_match_bootstrap(self):
        cases = {
            "malformed config": lambda: self.write_config("{bad"),
            "invalid feature type": lambda: self.write_config({"vaultPath": str(self.vault), "features": []}),
            "wrong selected vault": lambda: self.write_config({"vaultPath": str(self.root / "other")}),
            "user-owned log": lambda: (self.vault / "wiki/log.md").write_text("# My log\n", encoding="utf-8"),
            "user-owned index": lambda: (self.vault / "wiki/index.md").write_text("# Mine\n", encoding="utf-8"),
            "wiki is a file": lambda: (shutil.rmtree(self.vault / "wiki"), (self.vault / "wiki").write_text("x")),
            "vault is a file": lambda: (shutil.rmtree(self.vault), self.vault.write_text("x")),
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                if self.vault.is_dir():
                    shutil.rmtree(self.vault)
                elif self.vault.exists():
                    self.vault.unlink()
                if self.config.exists():
                    self.config.unlink()
                (self.vault / "wiki").mkdir(parents=True)
                arrange()
                owned = tree_snapshot(self.vault, self.config.parent)
                for args in ((), ("--configure",)):
                    error = self.assert_parity(*args)
                    if "code" not in error:
                        # Configuration does not inspect scaffold-only collisions; parity is still asserted.
                        continue
                    applied = self.setup_cli(*args, "--apply", "--confirm", "0" * 64)
                    self.assertEqual(json.loads(applied.stdout)["code"], "setup-refused")
                self.assertEqual(tree_snapshot(self.vault, self.config.parent), owned)

    def test_symlinked_config_path_is_refused_like_bootstrap(self):
        real = self.root / "real-config"
        real.mkdir()
        self.config.parent.symlink_to(real, target_is_directory=True)
        self.vault.mkdir()
        self.assertEqual(self.assert_parity("--configure")["code"], "setup-refused")

    # -- approval binding ----------------------------------------------------
    def test_stale_or_missing_approval_is_refused_without_writes(self):
        (self.vault / "wiki").mkdir(parents=True)
        preview = self.assert_parity()
        (self.vault / "wiki/new.md").write_text("---\ntype: note\n---\n# New\n", encoding="utf-8")
        before = tree_snapshot(self.vault)
        for extra in (["--confirm", preview["planHash"]], [], ["--confirm", "wrong"]):
            with self.subTest(extra=extra):
                result = self.setup_cli("--apply", *extra)
                self.assertEqual(result.returncode, 1)
                error = json.loads(result.stdout)
                self.assertEqual(error["code"], "stale-plan")
                self.assertIn("preview again", error["error"])
                direct = self.direct("--apply", *extra)
                self.assertEqual(direct.returncode, 1)
                self.assertIn("stale or unconfirmed plan", direct.stderr)
                self.assertEqual(tree_snapshot(self.vault), before)

    def test_hashes_are_interchangeable_between_routes(self):
        self.vault.mkdir()
        preview = json.loads(self.direct().stdout)
        result = self.setup_cli("--apply", "--confirm", preview["planHash"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.vault / "wiki/quickstart.md").is_file())
        self.install_plugin()
        routed = json.loads(self.setup_cli("--configure").stdout)
        direct = self.direct("--configure", "--apply", "--confirm", routed["planHash"])
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["vaultPath"], str(self.vault))

    def test_concurrent_owner_settings_edit_survives_failed_apply(self):
        self.vault.mkdir()
        self.write_config({"vaultPath": None, "custom": "before"})
        settings = self.install_plugin()
        settings.unlink(missing_ok=True)
        config_bytes = self.config.read_bytes()
        preview = json.loads(self.setup_cli("--configure").stdout)
        sys.modules.pop("wiki_cli_bootstrap", None)
        with mock.patch.dict(os.environ, {"OBSIDIAN_AGENT_CONFIG": str(self.config)}):
            cli = load_source("osb_setup_test_cli", str(CLI))
            bootstrap = load_source("osb_setup_test_bootstrap", str(BOOTSTRAP))
            planned = json.loads(next(item["content"] for item in bootstrap.plan_for(self.vault, self.config, configure=True)["writes"]
                                      if item["path"].endswith("data.json")))
            real_matches = bootstrap._public_parent_matches
            injected = []

            def owner_edits_after_replacement(path, identity):
                # The Obsidian app rewrites settings after bootstrap replaced them.
                if path == settings.parent and not injected and settings.exists() and json.loads(settings.read_text()) == planned:
                    injected.append(True)
                    settings.write_text('{"external": "edit"}', encoding="utf-8")
                    return False
                return real_matches(path, identity)

            with mock.patch.object(bootstrap, "_public_parent_matches", side_effect=owner_edits_after_replacement), \
                    mock.patch.object(cli, "load_source", side_effect=lambda name, path: bootstrap if name == "wiki_cli_bootstrap" else load_source(name, path)):
                with self.assertRaises(cli.SetupError) as raised:
                    cli.setup(str(self.vault), True, True, preview["planHash"])
        self.assertTrue(injected)
        self.assertEqual(raised.exception.code, "setup-refused")
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"external": "edit"}', "owner edit survives rollback")
        self.assertEqual(self.config.read_bytes(), config_bytes, "owned config replacement is rolled back")
        self.assertFalse((self.vault / ".gitignore").exists())

    # -- interface -----------------------------------------------------------
    def test_invalid_arguments_are_structured_and_write_nothing(self):
        self.vault.mkdir()
        before = tree_snapshot(self.vault)
        cases = {
            ("setup", "--vault", str(self.vault), "--config", str(self.config)): "OBSIDIAN_AGENT_CONFIG",
            ("setup",): "requires --vault",
            ("setup", "terms", "--vault", str(self.vault)): "query terms",
            ("setup", "--vault", str(self.vault), "--limit", "3"): "--limit",
            ("setup", "--vault", str(self.vault), "--plan-hash", "x"): "--plan-hash",
            ("setup", "--vault", str(self.vault), "--confirm", "x"): "--confirm requires --apply",
            ("doctor", "--apply"): "require setup",
            ("search", "x", "--configure"): "require setup",
        }
        for argv, message in cases.items():
            with self.subTest(argv=argv):
                result = self.call([sys.executable, str(CLI), *argv, "--json"])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                error = json.loads(result.stdout)
                self.assertEqual(error["code"], "invalid-arguments")
                self.assertIn(message, error["error"])
                text = self.call([sys.executable, str(CLI), *argv])
                self.assertEqual(text.returncode, 2)
                self.assertEqual(text.stdout, "")
                self.assertIn(message, text.stderr)
        self.assertEqual(tree_snapshot(self.vault), before)
        self.assertFalse(self.config.exists())

    def test_human_output_previews_applies_and_reports_errors(self):
        self.vault.mkdir()
        preview = self.setup_cli(json_output=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        plan_hash = json.loads(self.setup_cli().stdout)["planHash"]
        self.assertIn(f"Plan hash: {plan_hash}\n", preview.stdout)
        self.assertIn(f"Write: {self.vault / 'wiki/quickstart.md'}\n", preview.stdout)
        self.assertIn(f"OBSIDIAN_AGENT_CONFIG={shlex.quote(str(self.config))} obsidian-second-brain setup", preview.stdout)
        self.assertIn(f"--apply --confirm {plan_hash}", preview.stdout)
        unplugged = self.setup_cli("--configure", json_output=False)
        self.assertIn("requires Obsidian Git installed and enabled", unplugged.stdout)
        self.assertNotIn("--apply --confirm", unplugged.stdout)
        self.assertIn("Stage: ", preview.stdout)
        self.assertFalse((self.vault / "wiki").exists())
        stale = self.setup_cli("--apply", "--confirm", "wrong", json_output=False)
        self.assertEqual((stale.returncode, stale.stdout), (1, ""))
        self.assertIn("obsidian-second-brain: stale or unconfirmed plan", stale.stderr)
        applied = self.setup_cli("--apply", "--confirm", plan_hash, json_output=False)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn(f"Applied scaffold plan {plan_hash}\n", applied.stdout)
        self.install_plugin({"disablePush": True})
        self.write_config({"vaultPath": str(self.vault)})
        configure = self.setup_cli("--configure", json_output=False)
        self.assertNotIn("features.autoCommit", configure.stdout)
        self.assertNotIn("disablePush", configure.stdout, "preserved settings are not proposed changes")
        self.assertIn("--configure --apply --confirm", configure.stdout)
        noop = self.setup_cli(json_output=False)
        self.assertIn("No changes planned.", noop.stdout)
        self.assertNotIn("--apply --confirm", noop.stdout)

    def test_human_apply_hint_binds_absolute_config_selection(self):
        self.vault.mkdir()
        self.env["OBSIDIAN_AGENT_CONFIG"] = "relative cfg/p.json"
        absolute = self.outside / "relative cfg/p.json"
        preview = self.setup_cli(json_output=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(f"OBSIDIAN_AGENT_CONFIG={shlex.quote(str(absolute))} obsidian-second-brain setup", preview.stdout)
        plan_hash = json.loads(self.setup_cli().stdout)["planHash"]
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(absolute)
        applied = self.call([sys.executable, str(CLI), "setup", "--vault", str(self.vault), "--apply", "--confirm", plan_hash],
                            cwd=self.root)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)

    def test_launcher_reports_unstartable_interpreter(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for the package launcher")
        env = {**self.env, "PYTHON": str(self.root / "missing python")}
        result = subprocess.run([node, str(LAUNCHER), "setup", "--vault", str(self.vault)], cwd=self.outside,
                                env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("cannot start Python interpreter", result.stderr)
        self.assertIn("Python 3.12+", result.stderr)
        self.assertIn("PYTHON=", result.stderr)
        self.assertFalse(self.vault.exists())
        routed = subprocess.run([node, str(LAUNCHER), "setup", "--vault", str(self.vault), "--json"], cwd=self.outside,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(routed.returncode, 0, routed.stderr)
        self.assertEqual(json.loads(routed.stdout)["planHash"], json.loads(self.direct().stdout)["planHash"])

    # -- removal of the 3.x keys -------------------------------------------
    def old_config(self, **overrides):
        """A ready obsidian-git vault whose config still holds both removed keys among unrelated settings."""
        (self.vault / "wiki").mkdir(parents=True, exist_ok=True)
        self.install_plugin({})
        value = {"zeta": {"b": 1, "a": [2]}, "vaultPath": str(self.vault),
                 "features": {"autoCommit": True, "guard": False, "toc": None, "custom": "kept"},
                 "pi": {"toolExposure": "codemode"}, "python": sys.executable, **overrides}
        self.write_config(value)
        return value

    def refused(self, *args):
        """Setup refuses and writes nothing."""
        before = tree_snapshot(self.vault, self.config.parent)
        result = self.setup_cli(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(tree_snapshot(self.vault, self.config.parent), before)
        return json.loads(result.stdout)

    def start_unfinished_batch(self, vault=None):
        vault = vault or self.vault
        batch = load_source("setup_test_batch", str(SCRIPTS / "wiki_batch.py"))
        bundle = {"version": 1, "operations": [{"path": "wiki/alpha.md", "expectedHash": None, "content": PAGE}]}
        plan = batch.inspect(vault, bundle, self.config)
        with mock.patch.object(batch, "_publish", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            batch.apply(vault, bundle, self.config, plan["planHash"])
        return next((vault / ".vault-meta/lifecycle/batches").glob("*.json"))

    def start_lifecycle_update(self):
        (self.vault / "wiki").mkdir(parents=True, exist_ok=True)
        (self.vault / "wiki/beta.md").write_text(PAGE, encoding="utf-8")
        result = self.call([sys.executable, str(SCRIPTS / "wiki_lifecycle.py"), "capture", "--vault", str(self.vault),
                            "--cwd", str(self.vault), "--path", "wiki/beta.md"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_configure_removes_retired_keys_after_review_and_repeats_as_noop(self):
        value = self.old_config()
        original = self.config.read_bytes()
        preview = self.assert_parity("--configure")
        self.assertEqual(preview["plan"]["configDifferences"], {
            "features.autoCommit": {"from": True, "to": "<removed>"}, "features.toc": {"from": None, "to": "<removed>"}})
        human = self.setup_cli("--configure", json_output=False)
        self.assertIn('Config features.autoCommit: true -> "<removed>"', human.stdout)
        self.assertIn('Config features.toc: null -> "<removed>"', human.stdout)
        self.assertEqual(self.setup_cli("--configure", "--apply", "--confirm", "0" * 64).returncode, 1)
        self.assertEqual(self.config.read_bytes(), original)
        self.apply(preview, "--configure")
        del value["features"]["autoCommit"], value["features"]["toc"]
        self.assertEqual(self.config.read_text(encoding="utf-8"), json.dumps(value, indent=2) + "\n")
        repeat = self.assert_parity("--configure")
        self.assertEqual((repeat["plan"]["configDifferences"], repeat["plan"]["writes"]), ({}, []))

    def test_one_retired_key_of_any_json_value_may_leave_features_empty(self):
        for name, removed in (("toc", {"nested": [1, "two"]}), ("autoCommit", "\u00fc"), ("autoCommit", 0), ("toc", [])):
            with self.subTest(name=name, removed=removed):
                self.old_config(features={name: removed})
                preview = self.assert_parity("--configure")
                self.assertEqual(preview["plan"]["configDifferences"], {f"features.{name}": {"from": removed, "to": "<removed>"}})
                self.apply(preview, "--configure")
                self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["features"], {})

    def test_config_edit_after_the_preview_is_preserved(self):
        value = self.old_config()
        preview = self.assert_parity("--configure")
        value["features"]["autoCommit"] = False
        self.write_config(value)
        self.assertEqual(self.refused("--configure", "--apply", "--confirm", preview["planHash"])["code"], "stale-plan")

    def test_invalid_values_beside_retired_keys_are_still_refused(self):
        cases = (("features.guard", {"features": {"toc": True, "guard": "no"}}),
                 ("features.retrievalRefresh", {"features": {"autoCommit": 1, "retrievalRefresh": 1}}),
                 ("python must be", {"python": "relative"}),
                 ("sync-owner-invalid", {"sync": {"owner": "bogus"}}),
                 ("vaultPath must be", {"vaultPath": 5}),
                 ("features must be", {"features": ["toc"]}))
        for expected, overrides in cases:
            with self.subTest(expected=expected):
                self.old_config(**overrides)
                for args in (("--configure",), ()):
                    error = self.refused(*args)["error"]
                    self.assertIn(expected, error)
                    self.assertNotIn("has been removed", error)

    def test_only_reviewed_configure_reads_past_retired_keys(self):
        self.old_config()
        self.assertIn("has been removed", self.refused()["error"])
        before = self.config.read_bytes()
        self.call([sys.executable, str(CLI), "doctor", "--vault", str(self.vault), "--json"])
        self.assertEqual(self.config.read_bytes(), before)

    def test_unfinished_batch_refuses_the_removal(self):
        value = self.old_config()
        del value["features"]["autoCommit"], value["features"]["toc"]
        self.write_config(value)
        journal = self.start_unfinished_batch()
        self.old_config()
        error = self.refused("--configure")
        self.assertEqual(error["code"], "unfinished-work")
        self.assertIn("1 unfinished page batch", error["error"])
        self.assertIn("restoring the exact config it was started with lets it finish", error["error"])
        removed = self.config.read_bytes()
        self.write_config(value)  # that restore: the bytes the batch's approval is bound to
        load_source("setup_test_batch", str(SCRIPTS / "wiki_batch.py")).recover(self.vault, journal.stem, self.config)
        self.config.write_bytes(removed)
        self.assert_parity("--configure")
        journal.write_text("{", encoding="utf-8")
        self.assertIn("1 unreadable batch journal", self.refused("--configure")["error"])

    def test_unfinished_lifecycle_update_refuses_the_removal(self):
        """In the vault, and in the external state of sync.owner external, where the locks then go too."""
        for owner in ("obsidian-git", "external"):
            with self.subTest(owner=owner):
                self.vault, self.config = self.root / owner / "vault", self.root / owner / "properties.json"
                self.env.update({"OBSIDIAN_AGENT_CONFIG": str(self.config), "XDG_STATE_HOME": str(self.root / "state")})
                value = self.old_config(**({} if owner == "obsidian-git" else {"sync": {"owner": owner}}))
                self.write_config({**value, "features": {}})
                self.apply(self.assert_parity("--configure"), "--configure")
                self.start_lifecycle_update()
                self.write_config(value)
                error = self.refused("--configure")
                self.assertEqual(error["code"], "unfinished-work")
                self.assertIn("unfinished lifecycle update", error["error"])
                next(self.root.rglob("state.json")).unlink()
                self.apply(self.assert_parity("--configure"), "--configure")
                self.assertNotIn("toc", json.loads(self.config.read_text(encoding="utf-8"))["features"])

    def test_apply_rechecks_unfinished_work_under_the_writer_locks(self):
        self.old_config()
        (self.vault / ".vault-meta/lifecycle/batches").mkdir(parents=True)
        bootstrap = load_source("setup_test_bootstrap", str(BOOTSTRAP))
        plan = bootstrap.plan_for(self.vault, self.config, configure=True)
        original = self.config.read_bytes()
        life = self.vault.resolve() / ".vault-meta/lifecycle"
        real, held = bootstrap._refuse_unfinished_work, []

        def recheck(vault):
            if (life / "batches/writer.lock").exists():  # the second check, about to write
                held.append((is_locked(life / "batches/writer.lock"), is_locked(life / "finalize.lock")))
                (life / "state.json").write_text(json.dumps({"version": 1, "vault": str(self.vault.resolve()),
                                                             "pending": {"wiki/beta.md": {"captures": {}}}}),
                                                 encoding="utf-8")
            real(vault)

        with mock.patch.object(bootstrap, "_refuse_unfinished_work", recheck), \
                self.assertRaisesRegex(ValueError, "unfinished"):
            bootstrap.apply_plan(plan)
        self.assertEqual(held, [(True, True)])
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(is_locked(life / "batches/writer.lock") or is_locked(life / "finalize.lock"))

    def test_apply_takes_locks_only_in_lifecycle_directories_that_exist(self):
        """The ignore rules are not written or checked yet, so no directory is created for a lock."""
        for existing, expected in ((".vault-meta", []),
                                   (".vault-meta/lifecycle", ["lifecycle", "lifecycle/finalize.lock"])):
            with self.subTest(existing=existing):
                self.vault, self.config = self.root / existing / "vault", self.root / existing / "properties.json"
                self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
                self.old_config()
                (self.vault / existing).mkdir(parents=True)
                self.apply(self.assert_parity("--configure"), "--configure")
                meta = self.vault / ".vault-meta"
                self.assertEqual(sorted(path.relative_to(meta).as_posix() for path in meta.rglob("*")), expected)

    def test_a_pending_retrieval_retry_names_the_build_that_clears_it(self):
        self.old_config()
        state = self.vault / ".vault-meta/lifecycle/state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"version": 1, "vault": str(self.vault), "pending": {},
                                     "retrieval": {"owner": "o", "token": "t", "lastError": "interrupted"}}),
                         encoding="utf-8")
        error = self.refused("--configure")["error"]
        self.assertIn("pending retrieval retry", error)
        self.assertNotIn("lifecycle update", error)
        command = re.search(r"Clear it with `(.*?)`, then preview again", error).group(1)
        self.env.pop("OBSIDIAN_AGENT_CONFIG")  # the pasted command selects the config itself
        built = self.call(["sh", "-c", command])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        self.apply(self.assert_parity("--configure"), "--configure")

    def test_unfinished_work_in_the_override_vault_refuses_the_removal(self):
        """Its batches are bound to the same config, so the removal would leave them unrecoverable."""
        value = self.old_config()
        other = self.root / "other vault"
        (other / "wiki").mkdir(parents=True)
        self.write_config({**value, "features": {}})
        preview = self.assert_parity("--configure")  # saved before the batch, applied after it
        self.write_config({**value, "features": {}})
        self.start_unfinished_batch(other)
        self.write_config(value)
        preview = self.assert_parity("--configure")
        self.env["OBSIDIAN_VAULT_PATH"] = str(other)
        for args in (("--configure",), ("--configure", "--apply", "--confirm", preview["planHash"])):
            with self.subTest(args=args):
                self.assertIn(f"{other} has 1 unfinished page batch", self.refused(*args)["error"])
        self.env["OBSIDIAN_VAULT_PATH"] = str(self.root / "unmounted")
        self.apply(self.assert_parity("--configure"), "--configure")

    def test_apply_locks_and_checks_the_override_vault_once(self):
        other = self.root / "other vault"
        lives = [vault.resolve() / ".vault-meta/lifecycle" for vault in (self.vault, other)]
        for life in lives:
            (life / "batches").mkdir(parents=True)
        bootstrap = load_source("setup_test_bootstrap", str(BOOTSTRAP))
        alias = self.root / "alias"
        alias.symlink_to(self.vault)
        real = bootstrap._refuse_unfinished_work
        # The same vault under another name is locked once: twice would deadlock the second flock.
        for override, expected in ((other, [True, True]), (alias, [True])):
            with self.subTest(override=override.name):
                self.old_config()
                held = []

                def recheck(vault):
                    held[:] = [is_locked(life / "batches/writer.lock") and is_locked(life / "finalize.lock")
                               for life in lives if (life / "finalize.lock").exists()]
                    real(vault)

                with mock.patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": str(override)}), \
                        mock.patch.object(bootstrap, "_refuse_unfinished_work", recheck):
                    bootstrap.apply_plan(bootstrap.plan_for(self.vault, self.config, configure=True))
                self.assertEqual(held, expected)
                for life in lives:
                    (life / "batches/writer.lock").unlink(missing_ok=True)
                    (life / "finalize.lock").unlink(missing_ok=True)

    def test_configure_adds_ignore_rules_to_a_crlf_gitignore(self):
        for name, original in (("ended", b"*.tmp\r\nprivate/\r\n"), ("unended", b"*.tmp\r\nprivate/")):
            with self.subTest(name=name):
                self.vault, self.config = self.root / name / "vault", self.root / name / "properties.json"
                self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
                value = self.old_config()
                self.write_config({**value, "features": {}})
                subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env=self.env)
                ignore = self.vault / ".gitignore"
                ignore.write_bytes(original)
                self.apply(self.assert_parity("--configure"), "--configure")
                content = ignore.read_bytes()
                self.assertTrue(content.startswith(original + (b"" if original.endswith(b"\n") else b"\r\n")))
                self.assertNotIn(b"\n", content.replace(b"\r\n", b""))
                for probe in ("a.tmp", "private/x", ".vault-meta/lifecycle/state.json", ".vault-meta/retrieval/x",
                              ".vault-meta/okf-index-ownership.json", ".obsidian/workspace.json"):
                    self.assertEqual(self.call(["git", "-C", str(self.vault), "check-ignore", "-q", probe]).returncode, 0,
                                     probe)
                self.assertEqual(self.assert_parity("--configure")["plan"]["writes"], [])

    def test_failed_removal_restores_the_original_config_bytes(self):
        self.old_config()
        original = ('{"vaultPath":   ' + json.dumps(str(self.vault)) + ',\r\n\t"features": {"toc": 1}}\r\n').encode()
        self.config.write_bytes(original)
        preview = self.assert_parity("--configure")
        self.vault.chmod(0o500)  # the .gitignore write, which follows the config's, fails
        try:
            result = self.setup_cli("--configure", "--apply", "--confirm", preview["planHash"])
        finally:
            self.vault.chmod(0o700)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Permission denied", json.loads(result.stdout)["error"])
        self.assertEqual(self.config.read_bytes(), original)
        self.apply(preview, "--configure")
        self.assertNotIn("toc", self.config.read_text(encoding="utf-8"))

    def test_rollback_never_overwrites_a_foreign_config_edit(self):
        self.old_config()
        bootstrap = load_source("setup_test_bootstrap", str(BOOTSTRAP))
        plan = bootstrap.plan_for(self.vault, self.config, configure=True)
        real = bootstrap._directory_fd

        def foreign_edit_then_fail(path, created):
            if path == self.vault and "autoCommit" not in self.config.read_text(encoding="utf-8"):
                self.config.write_text('{"foreign": true}', encoding="utf-8")
                raise OSError("later write failed")
            return real(path, created)

        with mock.patch.object(bootstrap, "_directory_fd", foreign_edit_then_fail), \
                self.assertRaisesRegex(ValueError, "rollback left these paths"):
            bootstrap.apply_plan(plan)
        self.assertEqual(self.config.read_text(encoding="utf-8"), '{"foreign": true}')

    def test_rejection_names_a_command_that_works_when_pasted(self):
        """Through a real shell, with spaces and quotes in both paths, for every sync.owner."""
        for index, owner in enumerate(("obsidian-git", "external", "none")):
            with self.subTest(owner=owner):
                root = self.root / f"{index} it's \"q\" $HOME `x`"
                self.vault, self.config = root / "vault dir", root / "cfg dir" / "properties.json"
                self.old_config(**({} if owner == "obsidian-git" else {"sync": {"owner": owner}}))
                self.env["XDG_STATE_HOME"] = str(root / "state")
                _value, message = config_contract.load_config(self.config)
                command = re.search(r"features\.autoCommit has been removed; preview its removal with: `(.*)`$",
                                    message).group(1)
                env = {k: v for k, v in self.env.items() if k != "OBSIDIAN_AGENT_CONFIG"}

                def shell(text):
                    return subprocess.run(["sh", "-c", text], cwd=self.outside, env=env, text=True, capture_output=True)

                preview = shell(command)
                self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
                self.assertIn('Config features.toc: null -> "<removed>"', preview.stdout)
                self.assertNotIn("Config sync.owner", preview.stdout)
                confirm = re.search(r"--apply --confirm ([0-9a-f]{64})", preview.stdout).group(1)
                applied = shell(f"{command} --apply --confirm {confirm}")
                self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
                value, message = config_contract.load_config(self.config)
                self.assertIsNone(message)
                self.assertEqual(value["features"], {"guard": False, "custom": "kept"})
                self.assertEqual(value.get("sync"), None if owner == "obsidian-git" else {"owner": owner})

    def test_symlinked_config_command_names_its_target(self):
        value = self.old_config()
        target = self.root.resolve() / "dotfiles" / "properties.json"
        target.parent.mkdir()
        self.config.replace(target)
        self.config.symlink_to(target)
        self.assertIn("symlinked agent config path", self.refused("--configure")["error"])
        _value, message = config_contract.load_config(self.config)
        self.assertIn(f"OBSIDIAN_AGENT_CONFIG={shlex.quote(str(target))} ", message)
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(target)
        self.apply(self.assert_parity("--configure"), "--configure")
        self.assertTrue(self.config.is_symlink())
        written = json.loads(target.read_text(encoding="utf-8"))
        self.assertNotIn("autoCommit", written["features"])
        self.assertEqual(written["zeta"], value["zeta"])

    def test_command_takes_the_vault_from_the_override_only_without_vaultpath(self):
        config = {"features": {"toc": True}}
        with mock.patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": str(self.vault)}):
            message = config_contract.validate_config(config, self.config)[1]
            self.assertIn(f"--vault {shlex.quote(str(self.vault))} ", message)
            message = config_contract.validate_config({**config, "vaultPath": "/other"}, self.config)[1]
            self.assertIn("--vault /other ", message)
        with mock.patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": ""}):
            self.assertIn("--vault '<absolute-vault-path>' ", config_contract.validate_config(config, self.config)[1])


if __name__ == "__main__":
    unittest.main()
