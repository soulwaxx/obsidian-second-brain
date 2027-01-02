"""sync.owner and the state-location resolver: external state never lands in the vault. Disposable dirs and HOME only."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MW = ROOT / "skills/wiki/scripts/okf_mw"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(MW))
import config_contract as CC
import state_layout as SL

HOOK = ROOT / "hooks/wiki-session.sh"
CLI = ROOT / "scripts/obsidian-second-brain.py"
# Shared vectors: tests/state-layout-ts.mjs pins the same ids for extensions/wiki.ts.
VECTORS = {
    "/vault": hashlib.sha256(b"/vault").hexdigest()[:16],
    "/Users/me/My Drive/Caf\u00e9 vault": hashlib.sha256("/Users/me/My Drive/Caf\u00e9 vault".encode("utf-8")).hexdigest()[:16],
}
PAGE = "---\ntype: note\n---\n\n# Gamma\n\nExternal state marker text.\n"
BATCH_PAGE = "---\ntype: note\n---\n\n# Delta\n\nBatch written page.\n"


def agreement_code(vault, owner: str) -> str | None:
    message = SL.agreement_message(vault, owner)
    return None if message is None else message.partition(":")[0]


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.xdg = self.root / "xdg state"
        self.home.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("OBSIDIAN_AGENT_CONFIG", "OBSIDIAN_VAULT_PATH", "WIKI_MIDDLEWARE_DIR"):
            self.env.pop(name, None)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.vault = self.root / "My Drive" / "Caf\u00e9 vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki/seed.md").write_text("---\ntype: note\n---\n\n# Seed\n\nSeed page for search.\n")
        self.config = self.root / "properties.json"

    def write_config(self, owner: str | None, **extra) -> None:
        value = {"vaultPath": str(self.vault), **extra}
        if owner is not None:
            value["sync"] = {"owner": owner}
        self.config.write_text(json.dumps(value))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)

    def vault_files(self) -> set[str]:
        return {path.relative_to(self.vault).as_posix() for path in self.vault.rglob("*")}


class ConfigContractTests(unittest.TestCase):
    def test_absent_is_obsidian_git_and_each_valid_value_is_kept(self):
        for config in (None, {}, {"sync": None}, {"sync": {}}, {"sync": {"owner": None}}):
            self.assertEqual(CC.sync_settings(config), {"owner": "obsidian-git", "valid": True, "error": None}, config)
        for owner in ("obsidian-git", "external", "none"):
            config = {"vaultPath": "/v", "sync": {"owner": owner}}
            self.assertEqual(CC.sync_settings(config)["owner"], owner)
            self.assertEqual(CC.validate_config(config, "c.json"), (config, None))

    def test_invalid_values_are_named_sync_owner_invalid(self):
        for bad in ({"sync": "external"}, {"sync": []}, {"sync": {"owner": "Dropbox"}}, {"sync": {"owner": 1}},
                    {"sync": {"owner": ["external"]}}, {"sync": {"owner": ""}}):
            with self.subTest(bad=bad):
                settings = CC.sync_settings(bad)
                self.assertFalse(settings["valid"])
                self.assertIsNone(settings["owner"])
                self.assertTrue(settings["error"].startswith("sync-owner-invalid:"))
                _value, error = CC.validate_config(bad, "c.json")
                self.assertIn("sync-owner-invalid", error)

    def test_removed_keys_are_still_rejected_by_name(self):
        for name in ("autoCommit", "toc"):
            _value, error = CC.validate_config({"features": {name: True}, "sync": {"owner": "external"}}, "c.json")
            self.assertIn(f"features.{name} has been removed", error)

    def test_config_helper_reports_sync_and_state(self):
        with tempfile.TemporaryDirectory() as raw:
            config = Path(raw) / "p.json"
            config.write_text(json.dumps({"vaultPath": raw, "sync": {"owner": "none"}}))
            env = {**os.environ, "HOME": raw, "XDG_STATE_HOME": str(Path(raw) / "xdg")}
            env.pop("OBSIDIAN_VAULT_PATH", None)
            out = json.loads(subprocess.run([sys.executable, str(ROOT / "scripts/config_contract.py"), str(config)],
                                            env=env, text=True, capture_output=True, check=True).stdout)
            self.assertEqual(out["sync"]["owner"], "none")
            self.assertTrue(out["state"]["agreement"].startswith("state-layout-missing"))
            self.assertEqual(out["state"]["kind"], "vault-meta")


class ResolverTests(Base):
    def test_id_is_stable_sha256_prefix_of_the_real_path_with_shared_vectors(self):
        for path, expected in VECTORS.items():
            self.assertEqual(SL._digest(path), expected)
        link = self.root / "link"
        link.symlink_to(self.vault)
        self.assertEqual(SL.state_id(link), SL.state_id(self.vault))
        self.assertEqual(SL.state_id(self.vault), SL._digest(os.path.realpath(self.vault)))
        self.assertEqual(len(SL.state_id(self.vault)), 16)
        self.assertNotEqual(SL.state_id(self.vault), SL.state_id(self.vault.parent))

    def test_xdg_state_home_is_honoured_and_home_is_the_fallback(self):
        expected = self.xdg.resolve() / "obsidian-second-brain/vaults" / SL.state_id(self.vault)
        self.assertEqual(SL.external_root(self.vault), expected)
        with mock.patch.dict(os.environ):
            os.environ.pop("XDG_STATE_HOME")
            self.assertEqual(SL.external_root(self.vault),
                             self.home.resolve() / ".local/state/obsidian-second-brain/vaults" / SL.state_id(self.vault))
            os.environ["XDG_STATE_HOME"] = "relative/state"  # not absolute: ignored, as the XDG rule says
            self.assertEqual(SL.external_root(self.vault).parents[2], self.home.resolve() / ".local/state")

    def test_default_layout_is_vault_meta_and_unchanged(self):
        layout = SL.resolve(self.vault)
        self.assertEqual((layout.kind, layout.root), ("vault-meta", self.vault / ".vault-meta"))
        self.assertEqual(layout.retrieval, self.vault / ".vault-meta/retrieval")
        self.assertEqual(layout.lifecycle, self.vault / ".vault-meta/lifecycle")
        self.assertEqual(SL.state_path(self.vault, ".vault-meta/retrieval/bm25.json"), self.vault / ".vault-meta/retrieval/bm25.json")
        self.assertFalse(self.xdg.exists(), "resolving never creates state")

    def test_create_external_is_atomic_private_idempotent_and_selects_the_layout(self):
        layout = SL.create_external(self.vault, "external")
        root = SL.external_root(self.vault)
        self.assertEqual((layout.kind, layout.root, layout.sync_owner), ("external", root, "external"))
        marker = root / "vault.json"
        self.assertEqual(json.loads(marker.read_text()),
                         {"schemaVersion": 1, "vault": str(self.vault), "syncOwner": "external"})
        self.assertEqual(mode(marker), 0o600)
        for directory in (root, root.parent, root.parent.parent):
            self.assertEqual(mode(directory), 0o700, directory)
        before = (marker.stat().st_ino, marker.read_bytes())
        SL.create_external(self.vault, "external")
        self.assertEqual(before, (marker.stat().st_ino, marker.read_bytes()), "an identical marker is not rewritten")
        self.assertEqual([p.name for p in root.iterdir()], ["vault.json"], "no temporary file is left")
        self.assertEqual(SL.resolve(self.vault).kind, "external")
        self.assertFalse((self.vault / ".vault-meta").exists())
        SL.create_external(self.vault, "none")  # same vault, other external owner: replaced atomically
        self.assertEqual(SL.resolve(self.vault).sync_owner, "none")
        with self.assertRaises(SL.StateLayoutError):
            SL.create_external(self.vault, "obsidian-git")

    def test_symlinked_component_is_refused(self):
        SL.create_external(self.vault, "external")
        root = SL.external_root(self.vault)
        for victim in (root.parent.parent, root.parent, root):
            moved = victim.with_name(victim.name + ".real")
            victim.rename(moved)
            victim.symlink_to(moved)
            try:
                with self.assertRaises(SL.StateLayoutError) as caught:
                    SL.resolve(self.vault)
                self.assertEqual(caught.exception.code, "state-layout-unsafe", victim)
                self.assertEqual(agreement_code(self.vault, "external"), "state-layout-unsafe")
                with self.assertRaises(SL.StateLayoutError):
                    SL.create_external(self.vault, "external")
            finally:
                victim.unlink()
                moved.rename(victim)
        marker = root / "vault.json"
        elsewhere = self.root / "elsewhere.json"
        marker.rename(elsewhere)
        marker.symlink_to(elsewhere)
        with self.assertRaises(SL.StateLayoutError):
            SL.resolve(self.vault)

    def test_marker_for_another_vault_is_refused_and_never_overwritten(self):
        SL.create_external(self.vault, "external")
        marker = SL.external_root(self.vault) / "vault.json"
        foreign = (json.dumps({"schemaVersion": 1, "vault": "/somewhere/else", "syncOwner": "external"}) + "\n").encode()
        marker.write_bytes(foreign)
        with self.assertRaises(SL.StateLayoutError) as caught:
            SL.resolve(self.vault)
        self.assertEqual(caught.exception.code, "state-layout-mismatch")
        for owner in ("external", "none"):
            with self.assertRaises(SL.StateLayoutError):
                SL.create_external(self.vault, owner)
        self.assertEqual(marker.read_bytes(), foreign)
        for owner in ("obsidian-git", "external", "none"):
            self.assertEqual(agreement_code(self.vault, owner), "state-layout-mismatch")
        marker.write_text("not json")
        self.assertEqual(agreement_code(self.vault, "external"), "state-layout-invalid")


class AgreementTests(Base):
    def test_the_three_codes(self):
        for owner in ("external", "none"):
            self.assertEqual(agreement_code(self.vault, owner), "state-layout-missing")
        self.assertIsNone(agreement_code(self.vault, "obsidian-git"))
        SL.create_external(self.vault, "external")
        self.assertEqual(agreement_code(self.vault, "obsidian-git"), "state-layout-unexpected")
        self.assertIsNone(agreement_code(self.vault, "external"))
        self.assertIsNone(agreement_code(self.vault, "none"))
        (SL.external_root(self.vault) / "vault.json").write_text(json.dumps(
            {"schemaVersion": 1, "vault": "/other", "syncOwner": "external"}))
        self.assertEqual(agreement_code(self.vault, "external"), "state-layout-mismatch")

    def test_config_level_agreement_names_the_code(self):
        config = {"vaultPath": str(self.vault), "sync": {"owner": "external"}}
        self.assertTrue(CC.state_agreement(config, self.vault).startswith("state-layout-missing: "))
        self.assertIsNone(CC.state_agreement({"vaultPath": str(self.vault)}, self.vault))
        self.assertTrue(CC.state_agreement({"sync": {"owner": "x"}}, self.vault).startswith("sync-owner-invalid"))
        SL.create_external(self.vault, "external")
        self.assertIsNone(CC.state_agreement(config, self.vault))
        self.assertTrue(CC.state_agreement({"vaultPath": str(self.vault)}, self.vault).startswith("state-layout-unexpected: "))


class ExternalEndToEndTests(Base):
    def run_hook(self, command, event=None, check=True):
        result = subprocess.run(["bash", str(HOOK), command], input=json.dumps(event) if event is not None else "",
                                text=True, capture_output=True, env=self.env, cwd=self.root)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def run_cli(self, *args, check=True):
        result = subprocess.run([sys.executable, str(CLI), *args], text=True, capture_output=True, env=self.env, cwd=self.root)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def write_event(self, page: Path, tool_id="tool-1"):
        return {"session_id": "sess", "tool_use_id": tool_id, "tool_name": "Write",
                "tool_input": {"file_path": str(page), "content": PAGE}}

    def lifecycle_round_trip(self, allowed_extra=()):
        state = SL.external_root(self.vault)
        page = self.vault / "wiki/gamma.md"
        start = self.run_hook("start", {"session_id": "sess", "source": "startup"})
        self.assertIn("Configured Obsidian wiki:", start.stdout)
        self.assertTrue((state / "retrieval/bm25.json").is_file(), "session start healed the BM25 index in the state dir")
        prewrite = self.run_hook("prewrite", self.write_event(page))
        self.assertNotIn("deny", prewrite.stdout)
        self.assertTrue((state / "lifecycle/state.json").is_file())
        page.write_text(PAGE)
        self.run_hook("postwrite", self.write_event(page))
        stop = self.run_hook("stop", {"session_id": "sess"})
        self.assertEqual(stop.stdout.strip(), "synced", stop.stdout + stop.stderr)
        self.assertIn("(./gamma.md)", (self.vault / "wiki/index.md").read_text())
        self.assertIn("gamma", (self.vault / "wiki/log.md").read_text().lower())
        # A reviewed batch: inspect, then apply with the approved plan hash.
        bundle = self.root / "bundle.json"
        bundle.write_text(json.dumps({"version": 1, "operations": [
            {"path": "wiki/delta.md", "expectedHash": None, "content": BATCH_PAGE}]}))
        inspected = json.loads(self.run_cli("batch-inspect", "--bundle", str(bundle), "--json").stdout)
        plan_hash = inspected["planHash"]
        applied = json.loads(self.run_cli("batch-apply", "--bundle", str(bundle), "--plan-hash", plan_hash, "--json").stdout)
        self.assertEqual(applied["phase"], "complete", applied)
        self.assertTrue(list((state / "lifecycle/batches").glob("*.json")))
        found = json.loads(self.run_cli("search", "Delta", "--json").stdout)
        self.assertEqual(found["results"][0]["path"], "wiki/delta.md")
        self.assertEqual(found["index"], str(state / "retrieval/bm25.json"))
        self.assertEqual(found["freshness"], "current-by-stat", found)
        # Nothing but the pages, generated indexes and the log landed in the vault.
        files = self.vault_files()
        self.assertFalse([name for name in files if ".vault-meta" in name], files)
        self.assertFalse((self.vault / ".gitignore").exists())
        allowed = {"wiki", "wiki/seed.md", "wiki/gamma.md", "wiki/delta.md", "wiki/log.md", "wiki/index.md", *allowed_extra}
        self.assertEqual({name for name in files if not name.endswith("/index.md")} - allowed, set(), files)
        # The state directory holds retrieval, lifecycle and the ownership journal, privately.
        for name in ("vault.json", "retrieval/bm25.json", "lifecycle/state.json", "okf-index-ownership.json"):
            self.assertTrue((state / name).is_file(), name)
            self.assertEqual(mode(state / name), 0o600, name)
        for directory in (state, state / "retrieval", state / "lifecycle", state / "lifecycle/batches"):
            self.assertEqual(mode(directory), 0o700, directory)
        journal = json.loads((state / "okf-index-ownership.json").read_text())
        self.assertIn("wiki/index.md", journal["entries"])

    def test_non_git_vault_keeps_every_state_file_outside_the_vault(self):
        self.write_config("external")
        SL.create_external(self.vault, "external")
        self.lifecycle_round_trip()

    def test_shell_run_snapshot_and_out_of_band_detection_use_the_state_dir(self):
        self.write_config("external")
        SL.create_external(self.vault, "external")
        life = SL.external_root(self.vault) / "lifecycle"
        self.run_hook("start", {"session_id": "sess", "source": "startup"})
        pre = {"session_id": "sess", "cwd": str(self.vault), "tool_input": {"command": "sed -i s/Seed/Seeded/ wiki/seed.md"}}
        self.run_hook("bash-pre", pre)
        self.assertTrue((life / "oob-claude_sess.json").is_file())
        self.assertEqual(mode(life / "oob-claude_sess.json"), 0o600)
        (self.vault / "wiki/seed.md").write_text("---\ntype: note\n---\n\n# Seeded\n\nChanged out of band.\n")
        stop = self.run_hook("stop", {"session_id": "sess"})
        self.assertFalse((life / "oob-claude_sess.json").exists(), "the run's snapshot is consumed by the detect step")
        self.assertIn("seed", json.loads(stop.stdout.strip().splitlines()[-1])["systemMessage"])
        self.assertFalse(self.vault_files() & {".vault-meta"})
        # A stale snapshot is found (and dropped) through the same directory by the fast recall path.
        self.run_hook("bash-pre", pre)
        self.assertTrue((life / "oob-claude_sess.json").is_file())
        self.run_hook("recall", {"session_id": "sess", "prompt": "anything"})
        self.assertFalse((life / "oob-claude_sess.json").exists())

    def test_hook_json_and_the_resolver_agree(self):
        import hook_json
        self.assertEqual(hook_json.lifecycle_dir(str(self.vault)), str(self.vault / ".vault-meta/lifecycle"))
        SL.create_external(self.vault, "external")
        self.assertEqual(hook_json.lifecycle_dir(str(self.vault)), str(SL.external_root(self.vault) / "lifecycle"))
        self.assertEqual(hook_json.lifecycle_dir(""), "")

    def test_sync_owner_none_behaves_the_same(self):
        self.write_config("none")
        SL.create_external(self.vault, "none")
        self.lifecycle_round_trip()

    def test_vault_inside_an_unrelated_git_repo_is_not_gated(self):
        outer = self.root / "dotfiles"
        outer.mkdir()
        subprocess.run(["git", "init", "-q", str(outer)], check=True)
        moved = outer / "vault"
        self.vault.rename(moved)
        self.vault = moved
        (outer / ".gitignore").write_text("# ignores nothing relevant\n")
        self.write_config("external")
        SL.create_external(self.vault, "external")
        self.lifecycle_round_trip()
        self.assertFalse((outer / ".git/okf-index-ownership.json").exists(), "no ownership journal in the unrelated repository")

    def test_existing_unrecorded_index_is_refused_like_a_non_git_vault(self):
        self.write_config("external")
        SL.create_external(self.vault, "external")
        marked = "<!-- Generated by OKF middleware; do not edit. -->\n# Files\n\n- [stale](./stale.md)\n"
        (self.vault / "wiki/index.md").write_text(marked)
        self.run_hook("start", {"session_id": "sess", "source": "startup"})
        page = self.vault / "wiki/gamma.md"
        self.run_hook("prewrite", self.write_event(page))
        page.write_text(PAGE)
        self.run_hook("postwrite", self.write_event(page))
        stop = self.run_hook("stop", {"session_id": "sess"}, check=False)
        self.assertIn("unowned dirty bytes", stop.stdout + stop.stderr)
        self.assertEqual((self.vault / "wiki/index.md").read_text(), marked)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_external_config_without_marker_refuses_every_write_path_and_creates_nothing(self):
        self.write_config("external")
        before = {path.relative_to(self.vault).as_posix(): path.read_bytes()
                  for path in self.vault.rglob("*") if path.is_file()}
        start = self.run_hook("start", {"session_id": "sess", "source": "startup"})
        self.assertIn("state-layout-missing", start.stdout)
        page = self.vault / "wiki/gamma.md"
        denied = self.run_hook("prewrite", self.write_event(page))
        self.assertIn("deny", denied.stdout)
        self.assertIn("state-layout-missing", denied.stdout)
        page.write_text(PAGE)
        post = self.run_hook("postwrite", self.write_event(page))
        self.assertIn("state-layout-missing", post.stdout)
        stop = self.run_hook("stop", {"session_id": "sess"}, check=False)
        self.assertIn("state-layout-missing", stop.stdout + stop.stderr)
        self.assertEqual(self.run_hook("snapshot", check=False).returncode, 2)
        self.assertEqual(self.run_hook("detect", check=False).returncode, 2)
        # Direct lifecycle commands handed the selected config refuse too.
        for command in (["snapshot", "--owner", "o"], ["heal", "--retrieval-script", str(ROOT / "scripts/bm25-index.py")],
                        ["finalize", "--middleware", str(MW)]):
            result = subprocess.run([sys.executable, str(ROOT / "scripts/wiki_lifecycle.py"), command[0], "--vault", str(self.vault),
                                     "--config", str(self.config), *command[1:]], text=True, capture_output=True, env=self.env)
            self.assertEqual(result.returncode, 1, command)
            self.assertIn("state-layout-missing", result.stderr)
        # CLI write paths.
        bundle = self.root / "bundle.json"
        bundle.write_text(json.dumps({"version": 1, "operations": [{"path": "wiki/delta.md", "expectedHash": None, "content": BATCH_PAGE}]}))
        for args in (("build", "--json"), ("batch-inspect", "--bundle", str(bundle), "--json"),
                     ("batch-apply", "--bundle", str(bundle), "--plan-hash", "0" * 64, "--json")):
            result = self.run_cli(*args, check=False)
            self.assertEqual(result.returncode, 1, args)
            self.assertEqual(json.loads(result.stdout)["code"], "state-layout-missing", args)
        bridge = subprocess.run([sys.executable, str(ROOT / "scripts/pi_wiki_tools.py"), "batch-inspect"],
                                input=json.dumps({"operations": [{"path": "wiki/delta.md", "expectedHash": None, "content": BATCH_PAGE}]}),
                                text=True, capture_output=True, env=self.env, cwd=self.root)
        self.assertIn("state-layout-missing", bridge.stdout + bridge.stderr)
        # The read-only search still works and writes nothing.
        self.run_cli("search", "Seed", "--json")
        after = {path.relative_to(self.vault).as_posix(): path.read_bytes()
                 for path in self.vault.rglob("*") if path.is_file()}
        after.pop("wiki/gamma.md")
        self.assertEqual(before, after)
        self.assertFalse((self.vault / ".vault-meta").exists())
        self.assertFalse(self.xdg.exists(), "nothing was created in the state home either")

    def test_default_owner_with_an_external_marker_is_refused_as_unexpected(self):
        self.write_config(None)
        SL.create_external(self.vault, "external")
        start = self.run_hook("start", {"session_id": "sess", "source": "startup"})
        self.assertIn("state-layout-unexpected", start.stdout)
        result = self.run_cli("build", "--json", check=False)
        self.assertEqual(json.loads(result.stdout)["code"], "state-layout-unexpected")
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_invalid_sync_owner_refuses_in_the_hook_and_the_cli(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "sync": {"owner": "dropbox"}}))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        start = self.run_hook("start", {"session_id": "sess", "source": "startup"})
        self.assertIn("sync-owner-invalid", start.stdout)
        result = self.run_cli("batch-inspect", "--bundle", str(self.root / "none.json"), check=False)
        self.assertIn("sync-owner-invalid", result.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())


class ObsidianGitLayoutTests(Base):
    def test_default_owner_still_uses_vault_meta_and_ignores_the_state_home(self):
        self.write_config(None)
        result = subprocess.run(["bash", str(HOOK), "start"], input=json.dumps({"session_id": "s", "source": "startup"}),
                                text=True, capture_output=True, env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.vault / ".vault-meta/retrieval/bm25.json").is_file())
        self.assertFalse(self.xdg.exists())


LIFECYCLE = ROOT / "scripts/wiki_lifecycle.py"
BM25 = ROOT / "scripts/bm25-index.py"
SYNC = MW / "sync.py"
HOOK_JSON = ROOT / "scripts/hook_json.py"


class ShellWritePathTests(Base):
    """The documented shell-write commands compare the selected config's owner with the layout before any write."""

    def run_script(self, script, *args, env=None):
        return subprocess.run([sys.executable, str(script), *args], text=True, capture_output=True, env=env or self.env, cwd=self.root)

    def shell_commands(self):
        page = self.vault / "wiki/new.md"
        vault = str(self.vault)
        return {
            "capture": (LIFECYCLE, "capture", "--vault", vault, "--cwd", vault, "--path", str(page)),
            "record": (LIFECYCLE, "record", "--vault", vault, "--cwd", vault, "--path", str(page), "--validator", str(MW / "validate.py")),
            "finalize": (LIFECYCLE, "finalize", "--vault", vault, "--middleware", str(MW)),
            "snapshot": (LIFECYCLE, "snapshot", "--vault", vault, "--owner", "o"),
            "bm25-index build": (BM25, "build", "--vault", vault),
            "sync.py": (SYNC, vault),
            "sync.py dry run": (SYNC, vault, "--dry-run"),
            "ownership.py list": (MW / "ownership.py", "list", vault),
            "ownership.py forget": (MW / "ownership.py", "forget", vault, "wiki/index.md"),
            "ownership.py capture": (MW / "ownership.py", "capture", vault, "wiki/index.md"),
            "ownership.py record-file": (MW / "ownership.py", "record-file", vault, "wiki/index.md", "true", "null", str(self.root / "post")),
        }

    def assert_all_refused(self, code, env=None):
        for label, (script, *args) in self.shell_commands().items():
            with self.subTest(command=label):
                result = self.run_script(script, *args, env=env)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(code, result.stdout + result.stderr)
                self.assertFalse((self.vault / ".vault-meta").exists(), f"{label} created .vault-meta")

    def test_marker_deleted_with_an_external_config_refuses_every_documented_command(self):
        for owner in ("external", "none"):
            with self.subTest(owner=owner):
                self.write_config(owner)
                SL.create_external(self.vault, owner)
                (SL.external_root(self.vault) / "vault.json").unlink()
                self.assert_all_refused("state-layout-missing")

    def test_a_middleware_copy_outside_the_package_fails_closed_only_when_a_config_exists(self):
        copy = self.root / "copy/skills/wiki/scripts/okf_mw"
        shutil.copytree(MW, copy, ignore=shutil.ignore_patterns("__pycache__"))
        self.write_config("external")
        result = self.run_script(copy / "sync.py", str(self.vault))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("state-layout-unavailable", result.stdout + result.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())
        env = {**self.env, "OBSIDIAN_AGENT_CONFIG": str(self.root / "absent.json")}
        result = self.run_script(copy / "sync.py", str(self.vault), env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_config_is_selected_like_the_hook_selects_it(self):
        self.write_config("external")
        standard = self.home / ".config/obsidian-second-brain/properties.json"
        standard.parent.mkdir(parents=True)
        self.config.rename(standard)
        env = {key: value for key, value in self.env.items() if key != "OBSIDIAN_AGENT_CONFIG"}
        self.assert_all_refused("state-layout-missing", env=env)

    def test_an_obsidian_git_config_with_a_marker_is_refused_too(self):
        self.write_config(None)
        SL.create_external(self.vault, "external")
        self.assert_all_refused("state-layout-unexpected")

    def test_no_config_file_keeps_todays_behaviour(self):
        env = {key: value for key, value in self.env.items() if key != "OBSIDIAN_AGENT_CONFIG"}
        result = self.run_script(SYNC, str(self.vault), env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.run_script(BM25, "build", "--vault", str(self.vault), env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.vault / ".vault-meta/retrieval/bm25.json").is_file())

    def test_a_config_that_selects_another_vault_is_not_compared(self):
        other = self.root / "other vault"
        (other / "wiki").mkdir(parents=True)
        self.config.write_text(json.dumps({"vaultPath": str(other), "sync": {"owner": "external"}}))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        result = self.run_script(SYNC, str(self.vault))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The invocation override selects the vault exactly as in the hook, and then the config's owner applies to it.
        env = {**self.env, "OBSIDIAN_VAULT_PATH": str(other)}
        result = self.run_script(SYNC, str(other), env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("state-layout-missing", result.stdout + result.stderr)
        self.assertFalse((other / ".vault-meta").exists())

    def test_an_unreadable_config_refuses_and_the_matching_marker_allows(self):
        self.config.write_text("{not json")
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        result = self.run_script(SYNC, str(self.vault))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.vault / ".vault-meta").exists())
        self.write_config("external")
        SL.create_external(self.vault, "external")
        result = self.run_script(SYNC, str(self.vault))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())
        self.assertTrue((SL.external_root(self.vault) / "okf-index-ownership.json").is_file())

    @unittest.skipIf(os.geteuid() == 0, "root can search every directory")
    def test_a_config_directory_that_cannot_be_searched_is_not_a_missing_config(self):
        private = self.root / "private"
        private.mkdir()
        self.config = private / "properties.json"
        self.write_config("external")
        SL.create_external(self.vault, "external")
        standard = self.home / ".config/obsidian-second-brain"
        standard.mkdir(parents=True)
        shutil.copy(self.config, standard / "properties.json")
        capture, *args = self.shell_commands()["capture"]
        defaulted = {key: value for key, value in self.env.items() if key != "OBSIDIAN_AGENT_CONFIG"}
        for directory, env in ((private, self.env), (standard, defaulted)):
            with self.subTest(directory=directory.name):
                directory.chmod(0)
                try:
                    result = self.run_script(capture, *args, env=env)
                finally:
                    directory.chmod(0o700)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("cannot load", result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse((self.vault / ".vault-meta").exists())

    def test_discarding_a_stale_snapshot_needs_no_agreement(self):
        self.write_config("external")
        result = self.run_script(LIFECYCLE, "snapshot-discard", "--vault", str(self.vault), "--owner", "o")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())
        result = self.run_script(LIFECYCLE, "snapshot-discard", "--vault", str(self.vault), "--owner", "o", "--config", str(self.config))
        self.assertNotEqual(result.returncode, 0)


class OwnerConstantTests(unittest.TestCase):
    def test_the_owner_tuples_agree_and_the_loader_has_one_implementation(self):
        self.assertEqual(CC.SYNC_OWNERS, (CC.SYNC_OWNER_DEFAULT, *SL.EXTERNAL_OWNERS))
        self.assertEqual(CC.EXTERNAL_SYNC_OWNERS, SL.EXTERNAL_OWNERS)
        self.assertFalse(hasattr(SL, "SYNC_OWNERS"))
        import hook_json
        self.assertNotIn("spec_from_file_location", Path(hook_json.__file__).read_text())


class UnsafeStateRootTests(Base):
    """obsidian-git never depends on the state root; external and none still fail closed."""

    def break_root(self, how):
        """Make ``<xdg>/obsidian-second-brain`` symlinked, a file, or unreadable; returns what to undo."""
        self.xdg.mkdir(parents=True, exist_ok=True)
        app = self.xdg / "obsidian-second-brain"
        if how == "symlink":
            (self.root / "real-app" / "vaults").mkdir(parents=True)
            app.symlink_to(self.root / "real-app", target_is_directory=True)
        elif how == "file":
            app.write_text("not a directory")
        else:
            (app / "vaults").mkdir(parents=True)
            app.chmod(0)
            self.addCleanup(app.chmod, 0o700)

    def lifecycle(self, *args):
        return subprocess.run([sys.executable, str(LIFECYCLE), *args], text=True, capture_output=True, env=self.env, cwd=self.root)

    def test_obsidian_git_writes_and_the_hook_read_survive_every_kind_of_unsafe_root(self):
        for how in ("symlink", "file", "unreadable"):
            with self.subTest(how=how):
                self.setUp()
                self.break_root(how)
                self.write_config(None)
                fields = subprocess.run([sys.executable, str(HOOK_JSON), "config", str(self.config)], text=True,
                                        capture_output=True, env=self.env, cwd=self.root)
                self.assertEqual(fields.returncode, 0, fields.stderr)
                values = fields.stdout.split("\0")[:-1]
                self.assertEqual((len(values), values[2]), (12, ""), values)
                start = subprocess.run(["bash", str(HOOK), "start"], input=json.dumps({"session_id": "s", "source": "startup"}), text=True,
                                       capture_output=True, env=self.env, cwd=self.root)
                self.assertEqual(start.returncode, 0, start.stderr)
                self.assertNotIn("needs repair", start.stdout)
                self.assertIn("sync is Obsidian Git-owned", start.stdout)
                self.assertTrue((self.vault / ".vault-meta/retrieval/bm25.json").is_file())
                captured = self.lifecycle("capture", "--vault", str(self.vault), "--cwd", str(self.vault),
                                          "--path", str(self.vault / "wiki/new.md"), "--owner", "o", "--tool", "t", "--config", str(self.config))
                self.assertEqual(captured.returncode, 0, captured.stdout + captured.stderr)
                self.assertTrue((self.vault / ".vault-meta/lifecycle/state.json").is_file())
                report = CC.state_report({"vaultPath": str(self.vault)})
                self.assertEqual((report["agreement"], report["kind"]), (None, "vault-meta"))

    def test_external_and_none_still_fail_closed_without_raising(self):
        for owner in ("external", "none"):
            for how in ("symlink", "file", "unreadable"):
                with self.subTest(owner=owner, how=how):
                    self.setUp()
                    self.write_config(owner)
                    SL.create_external(self.vault, owner)
                    app = self.xdg / "obsidian-second-brain"
                    if how == "symlink":
                        moved = self.root / "moved-app"
                        app.rename(moved)
                        app.symlink_to(moved, target_is_directory=True)
                    elif how == "file":
                        shutil.rmtree(app)
                        app.write_text("not a directory")
                    else:
                        app.chmod(0)
                        self.addCleanup(app.chmod, 0o700)
                    report = CC.state_report({"vaultPath": str(self.vault), "sync": {"owner": owner}})
                    self.assertTrue(report["agreement"].startswith("state-layout-unsafe"), report)
                    captured = self.lifecycle("capture", "--vault", str(self.vault), "--cwd", str(self.vault),
                                              "--path", str(self.vault / "wiki/new.md"), "--config", str(self.config))
                    self.assertEqual(captured.returncode, 1)
                    self.assertIn("state-layout-unsafe", captured.stderr)
                    self.assertFalse((self.vault / ".vault-meta").exists())

    def test_a_config_for_another_vault_cannot_make_an_unsafe_root_write_into_an_external_vault(self):
        """The owner of this vault is unknown when the selected config targets another vault: no tolerance."""
        for how in ("symlink", "file", "unreadable"):
            with self.subTest(how=how):
                self.setUp()
                SL.create_external(self.vault, "external")  # the marker of vault B (self.vault)
                other = self.root / "vault A"
                (other / "wiki").mkdir(parents=True)
                self.config.write_text(json.dumps({"vaultPath": str(other)}))
                self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
                app = self.xdg / "obsidian-second-brain"
                if how == "symlink":
                    moved = self.root / "moved-app"
                    app.rename(moved)
                    app.symlink_to(moved, target_is_directory=True)
                elif how == "file":
                    shutil.rmtree(app)
                    app.write_text("not a directory")
                else:
                    app.chmod(0)
                    self.addCleanup(app.chmod, 0o700)
                page, vault = self.vault / "wiki/new.md", str(self.vault)
                commands = {
                    "capture": (LIFECYCLE, "capture", "--vault", vault, "--cwd", vault, "--path", str(page)),
                    "sync.py": (SYNC, vault),
                    "bm25-index build": (BM25, "build", "--vault", vault),
                    "ownership list": (MW / "ownership.py", "list", vault),
                }
                for label, (script, *args) in commands.items():
                    result = subprocess.run([sys.executable, str(script), *args], text=True, capture_output=True,
                                            env=self.env, cwd=self.root)
                    self.assertNotEqual(result.returncode, 0, f"{label}: {result.stdout}")
                    self.assertIn("state-layout-unsafe", result.stdout + result.stderr, label)
                    self.assertFalse((self.vault / ".vault-meta").exists(), f"{label} created .vault-meta")

    def test_a_permission_error_inspecting_the_root_is_refused_for_another_vaults_config(self):
        real_lstat = os.lstat

        def denied(path, *args, **kwargs):
            if "obsidian-second-brain" in str(path):
                raise PermissionError(13, "denied")
            return real_lstat(path, *args, **kwargs)

        other = self.root / "vault A"
        (other / "wiki").mkdir(parents=True)
        self.config.write_text(json.dumps({"vaultPath": str(other)}))
        with mock.patch.dict(os.environ, {"OBSIDIAN_AGENT_CONFIG": str(self.config)}):
            self.assertIsNone(CC.selected_state_agreement(self.vault))
            with mock.patch.object(SL.os, "lstat", side_effect=denied):
                self.assertTrue(CC.selected_state_agreement(self.vault).startswith("state-layout-unsafe"))
            # Without any config file the default owner (obsidian-git) stays tolerant; so does a config for this vault.
            self.write_config(None)
            with mock.patch.object(SL.os, "lstat", side_effect=denied):
                self.assertIsNone(CC.selected_state_agreement(self.vault))
        missing = self.root / "absent.json"
        with mock.patch.dict(os.environ, {"OBSIDIAN_AGENT_CONFIG": str(missing)}), \
                mock.patch.object(SL.os, "lstat", side_effect=denied):
            self.assertIsNone(CC.selected_state_agreement(self.vault))

    def test_a_readable_marker_is_still_unexpected_for_obsidian_git(self):
        self.write_config(None)
        SL.create_external(self.vault, "external")
        self.assertTrue(CC.state_agreement({"vaultPath": str(self.vault)}, self.vault).startswith("state-layout-unexpected"))
        self.assertIsNone(agreement_code(self.vault, "external"))

    def test_the_resolver_is_strict_unless_told_otherwise(self):
        self.break_root("file")
        with self.assertRaises(SL.StateRootUnsafe) as caught:
            SL.resolve(self.vault)
        self.assertEqual(caught.exception.code, "state-layout-unsafe")
        self.assertIsInstance(caught.exception, SL.StateLayoutError)
        self.assertEqual(SL.resolve(self.vault, tolerate_unsafe_root=True).kind, "vault-meta")
        self.assertIsNone(agreement_code(self.vault, "obsidian-git"))
        self.assertEqual(agreement_code(self.vault, "external"), "state-layout-unsafe")


class HookRepairTextTests(Base):
    """state-layout-* names the doctor/setup repair, never a config edit; other config errors keep their text."""

    def hook(self, command, event):
        return subprocess.run(["bash", str(HOOK), command], input=json.dumps(event), text=True, capture_output=True, env=self.env, cwd=self.root)

    def prewrite_event(self, path):
        return {"session_id": "sess", "tool_use_id": "t1", "tool_name": "Write", "tool_input": {"file_path": str(path), "content": PAGE}}

    def test_a_missing_marker_points_at_the_reviewed_setup(self):
        self.write_config("external")
        start = self.hook("start", {"session_id": "sess", "source": "startup"}).stdout
        self.assertIn("state-layout-missing", start)
        self.assertIn("--configure --sync-owner external", start)
        self.assertIn("doctor --vault", start)
        self.assertNotIn("Propose the exact minimal change", start)
        denied = json.loads(self.hook("prewrite", self.prewrite_event(self.vault / "wiki/x.md")).stdout)
        reason = denied["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("--configure --sync-owner external", reason)
        self.assertNotIn("only the selected config file may be repaired", reason)
        # Editing the config is not offered as the repair: the selected config is no longer a special target.
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_an_unexpected_marker_names_the_owner_the_marker_records(self):
        self.write_config(None)
        SL.create_external(self.vault, "none")
        start = self.hook("start", {"session_id": "sess", "source": "startup"}).stdout
        self.assertIn("state-layout-unexpected", start)
        self.assertIn("--configure --sync-owner none", start)
        self.assertNotIn("Propose the exact minimal change", start)

    def test_codes_without_a_setup_fix_say_to_inspect(self):
        self.write_config("external")
        SL.create_external(self.vault, "external")
        (SL.external_root(self.vault) / "vault.json").write_text(json.dumps({"schemaVersion": 1, "vault": "/other", "syncOwner": "external"}))
        start = self.hook("start", {"session_id": "sess", "source": "startup"}).stdout
        self.assertIn("state-layout-mismatch", start)
        self.assertNotIn("setup --vault", start)
        self.assertIn("inspect the state directory", start)

    def test_removed_keys_never_offer_a_manual_config_edit(self):
        """Only reviewed setup checks for unfinished work, so neither start nor a deny may suggest editing the config."""
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"toc": None}}))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        start = self.hook("start", {"session_id": "sess", "source": "startup"}).stdout
        hint = f"Do not edit {self.config} by hand. Run the preview command in the error"
        self.assertIn("preview its removal with:", start)
        self.assertIn(hint, start)
        self.assertNotIn("Propose the exact minimal change", start)
        (self.vault / ".obsidian").mkdir()
        self.config.write_text(json.dumps({"features": {"toc": None}}))  # no vaultPath: the other deny path
        unknown = self.hook("prewrite", self.prewrite_event(self.vault / "wiki/x.md")).stdout
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"toc": None}}))
        known = self.hook("prewrite", self.prewrite_event(self.vault / "wiki/x.md")).stdout
        for denied in (unknown, known):
            reason = json.loads(denied)["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn(hint, reason)
            self.assertNotIn("may be repaired", reason)

    def test_other_config_errors_keep_the_config_repair_text(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": "oops"}))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        start = self.hook("start", {"session_id": "sess", "source": "startup"}).stdout
        self.assertIn("Propose the exact minimal change", start)
        self.assertNotIn("--sync-owner", start)
        denied = json.loads(self.hook("prewrite", self.prewrite_event(self.vault / "wiki/x.md")).stdout)
        self.assertIn("only the selected config file may be repaired", denied["hookSpecificOutput"]["permissionDecisionReason"])

    def test_a_stale_snapshot_is_discarded_at_start_even_when_the_config_is_invalid(self):
        life = self.vault / ".vault-meta/lifecycle"
        life.mkdir(parents=True)
        snapshot = life / "oob-claude_sess.json"
        snapshot.write_text("{}")
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": "oops"}))
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        self.hook("start", {"session_id": "sess", "source": "startup"})
        # start only discards with --hook-input, as the Claude hook does
        result = subprocess.run(["bash", str(HOOK), "start", "--hook-input"], input=json.dumps({"session_id": "sess", "source": "startup"}),
                                text=True, capture_output=True, env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(snapshot.exists(), result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
