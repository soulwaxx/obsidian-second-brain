#!/usr/bin/env python3
"""A `~` in vaultPath (or the OBSIDIAN_VAULT_PATH override) must still select the vault.

Regression for issue #86 finding H1: the shell hook could not `cd` into a literal
`~/...`, so it exited 0 and every guard silently stopped. Uses a temporary HOME only.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks/obsidian-session.sh"
CONTRACT = ROOT / "scripts/config_contract.py"
CLI = ROOT / "scripts/obsidian-second-brain.py"


class TildeVaultPathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name).resolve() / "home"
        self.vault = self.home / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.config = self.home / ".config/obsidian-second-brain/properties.json"
        self.config.parent.mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.home), "OBSIDIAN_AGENT_CONFIG": str(self.config)}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)

    def tearDown(self):
        self.temp.cleanup()

    def write_config(self, vault_path):
        self.config.write_text(json.dumps({"vaultPath": vault_path}), encoding="utf-8")

    def hook(self, command, target=None, env=None):
        payload = json.dumps({"session_id": "s1", "tool_use_id": "t1", "tool_name": "Write",
                              "tool_input": {"file_path": str(target)}}) if target else ""
        return subprocess.run(["bash", str(HOOK), command], input=payload, cwd=self.home.parent, env=env or self.env,
                              text=True, capture_output=True)

    def assert_vault_guarded(self, env=None):
        denied = self.hook("prewrite", self.vault / "wiki/index.md", env)
        self.assertEqual(denied.returncode, 0, denied.stderr)
        self.assertTrue(denied.stdout, "a reserved index.md write must be denied, not silently allowed")
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        allowed = self.hook("prewrite", self.vault / "wiki/topic/page.md", env)
        self.assertEqual((allowed.returncode, allowed.stdout, allowed.stderr), (0, "", ""))
        start = self.hook("start", env=env)
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertIn(f"Configured Obsidian wiki: {self.vault}/wiki ", start.stdout)

    def test_config_contract_emits_expanded_vault_path(self):
        for configured, expected in (("~/vault", str(self.vault)), ("~", str(self.home)),
                                     (str(self.vault), str(self.vault)), ("relative/vault", "relative/vault")):
            self.write_config(configured)
            result = subprocess.run([sys.executable, str(CONTRACT), str(self.config)], env=self.env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["config"]["vaultPath"], expected, configured)

    def test_config_contract_expands_vault_path_of_an_invalid_config(self):
        self.config.write_text(json.dumps({"vaultPath": "~/vault", "features": "bad"}), encoding="utf-8")
        output = json.loads(subprocess.run([sys.executable, str(CONTRACT), str(self.config)], env=self.env, text=True,
                                           capture_output=True).stdout)
        self.assertIn("features must be an object", output["error"])
        self.assertEqual(output["config"]["vaultPath"], str(self.vault))

    def test_hook_guards_vault_selected_with_tilde_in_config(self):
        self.write_config("~/vault")
        self.assert_vault_guarded()

    def test_hook_guards_vault_selected_with_tilde_override(self):
        self.write_config(None)
        self.assert_vault_guarded({**self.env, "OBSIDIAN_VAULT_PATH": "~/vault"})

    def test_hook_with_absolute_vault_path_still_guards(self):
        self.write_config(str(self.vault))
        self.assert_vault_guarded()

    def test_doctor_reports_the_expanded_vault(self):
        self.write_config("~/vault")
        report = json.loads(subprocess.run([sys.executable, str(CLI), "doctor", "--json"], env=self.env, text=True,
                                           capture_output=True).stdout)
        self.assertEqual(report["vault"], str(self.vault))


if __name__ == "__main__":
    unittest.main()
