"""Reviewed legacy frontmatter correction using the real upgrade batch."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

UPGRADE = load_source("maintenance_autofix_upgrade", str(ROOT / "scripts/okf_upgrade.py"))
CLI = load_source("maintenance_autofix_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
STATE = load_source("maintenance_autofix_state", str(ROOT / "skills/wiki/scripts/okf_mw/state_layout.py"))


class Autofix(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / "vault"
        (self.vault / "wiki/concepts").mkdir(parents=True)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "sync": {"owner": "none"}}))
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                                                "OBSIDIAN_AGENT_CONFIG": str(self.config)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("OBSIDIAN_VAULT_PATH", None)
        STATE.create_external(self.vault, "none")
        self.page = self.vault / "wiki/concepts/a.md"
        self.original = b'\xef\xbb\xbf---\r\ntype: concept\r\n# keep\r\n"updated": \'2026-01-02\'  # date\r\nother: {x: "y"}\r\n---\r\nBody\r\n'
        self.page.write_bytes(self.original)

    def run_cli(self, *args):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/obsidian-second-brain.py"), "okf-upgrade",
                                 "--vault", str(self.vault), "--to", "0.3", *args, "--json"],
                                capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout)

    def plan(self):
        code, result = self.run_cli("--plan", "--steps", "legacy-updated")
        self.assertEqual(code, 0, result)
        return result

    def test_preview_apply_preserves_text_and_defaults(self):
        default = self.run_cli("--plan")[1]
        self.assertNotIn("legacy-updated", default["steps"])
        plan = self.plan()
        self.assertEqual(self.page.read_bytes(), self.original)
        edit = plan["operations"][0]["edits"][0]
        self.assertEqual(edit["before"], '"updated": \'2026-01-02\'  # date')
        self.assertEqual(edit["after"], '"last_updated": \'2026-01-02\'  # date')
        code, result = self.run_cli("--steps", "legacy-updated", "--apply", "--confirm", plan["planHash"])
        self.assertEqual(code, 0, result)
        self.assertEqual(self.page.read_bytes(), self.original.replace(b'"updated"', b'"last_updated"'))
        self.assertIsNone(self.plan()["planHash"])

    def test_conflicts_and_unsafe_yaml_reported_without_edits(self):
        for extra in (b'last_updated: 2026-01-02\n', b'updated: 2026-01-03\n', b'other: &x value\n'):
            with self.subTest(extra=extra):
                content = b'---\ntype: concept\nupdated: 2026-01-02\n' + extra + b'---\nBody\n'
                self.page.write_bytes(content)
                plan = self.plan()
                self.assertIsNone(plan["planHash"])
                self.assertTrue(plan["findings"]["manualEdit"] or plan["findings"]["unparseable"])
                self.assertEqual(self.page.read_bytes(), content)

    def test_concurrent_edit_refused(self):
        plan = self.plan()
        changed = self.original + b'concurrent\r\n'
        self.page.write_bytes(changed)
        code, result = self.run_cli("--steps", "legacy-updated", "--apply", "--confirm", plan["planHash"])
        self.assertEqual((code, result["code"]), (1, "stale-plan"))
        self.assertEqual(self.page.read_bytes(), changed)

    def test_nonliteral_key_and_invalid_date_are_manual(self):
        for content in (b'---\ntype: concept\n"up\\dated": 2026-01-02\n---\n',
                        b'---\ntype: concept\nupdated: not-a-date\n---\n'):
            with self.subTest(content=content):
                self.page.write_bytes(content)
                plan = self.plan()
                self.assertIsNone(plan["planHash"])
                self.assertTrue(plan["findings"]["manualEdit"] or plan["findings"]["unparseable"])
                self.assertEqual(self.page.read_bytes(), content)

    def test_interruption_and_recovery(self):
        plan = self.plan()
        real = UPGRADE.BATCH._call_lifecycle
        def interrupt(vault, path, batch_id, action, *args, **kwargs):
            if action == "finalize":
                raise UPGRADE.BATCH.BatchError("simulated interruption")
            return real(vault, path, batch_id, action, *args, **kwargs)
        output = io.StringIO()
        with mock.patch.object(UPGRADE.BATCH, "_call_lifecycle", interrupt), contextlib.redirect_stdout(output):
            code = UPGRADE.main(["--vault", str(self.vault), "--to", "0.3", "--steps", "legacy-updated",
                                 "--apply", "--confirm", plan["planHash"], "--json"],
                                config_path=CLI.config_path, resolve_vault=CLI.resolve_vault, load_config=CLI.load_config)
        self.assertEqual((code, json.loads(output.getvalue())["code"]), (1, "batch-interrupted"))
        code, result = self.run_cli("--recover", "--confirm", plan["planHash"])
        self.assertEqual((code, result.get("phase")), (0, "complete"), result)
        self.assertEqual(self.page.read_bytes(), self.original.replace(b'"updated"', b'"last_updated"'))


if __name__ == "__main__":
    unittest.main()
