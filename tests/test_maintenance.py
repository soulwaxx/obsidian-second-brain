#!/usr/bin/env python3
"""Standalone CLI tests for the read-only maintenance report."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintenance

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.root), "OBSIDIAN_AGENT_CONFIG": str(self.root / "config.json"), "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)
        self.write("a.md", "---\ntype: hub\nlast_updated: 2020-01-01\nx-osb-relationships:\n  - {type: related, target: wiki/b.md}\n---\n[[b]] [[absent]]\n# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        self.write("b.md", "---\ntype: concept\nlast_updated: 2021-01-01\n---\nbody\n")

    def write(self, name, text):
        path = self.vault / "wiki" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def cli(self, *args, vault=True):
        command = [sys.executable, "-B", str(CLI), "maintenance", "--json"]
        if vault:
            command += ["--vault", str(self.vault)]
        result = subprocess.run(command + list(args), env=self.env, text=True, capture_output=True)
        return result, json.loads(result.stdout) if result.stdout else None

    def test_findings_filters_and_pagination(self):
        result, first = self.cli("--limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr or first)
        self.assertGreater(first["total"], 3)
        collected = first["findings"][:]
        current = first
        while current["continuation"]:
            cont = current["continuation"]
            result, current = self.cli("--limit", "1", "--offset", str(cont["offset"]), "--expected-snapshot", cont["expectedSnapshot"])
            self.assertEqual(result.returncode, 0, result.stderr or current)
            collected += current["findings"]
        self.assertEqual({f["type"] for f in collected}, {"consolidation", "hub", "relationship"})
        self.assertEqual(len(collected), first["total"])
        for kind in ("consolidation", "hub", "relationship"):
            _, filtered = self.cli("--type", kind, "--page", "wiki/a.md", "--severity", "warning", "--scope", "wiki")
            self.assertTrue(filtered["findings"])
            self.assertTrue(all(f["type"] == kind and f["page"] == "wiki/a.md" and f["severity"] == "warning" for f in filtered["findings"]))
        self.write("b.md", "changed\n")
        result, stale = self.cli("--offset", "1", "--expected-snapshot", first["snapshot"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale", stale["error"])
        result, _ = self.cli("--offset", "1", "--expected-snapshot", first["snapshot"], "--type", "hub")
        self.assertNotEqual(result.returncode, 0)

    def test_visibility_safety_and_config(self):
        self.write(".hidden.md", "# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        self.write("index.md", "ignored")
        outside = self.root / "outside.md"
        outside.write_text("secret")
        (self.vault / "wiki" / "outside.md").symlink_to(outside)
        (self.vault / "wiki" / "linked-dir").symlink_to(self.root, target_is_directory=True)
        (self.root / "config.json").write_text(json.dumps({"vaultPath": str(self.vault)}))
        before = {str(p.relative_to(self.vault)): p.read_bytes() for p in self.vault.rglob("*") if p.is_file() and not p.is_symlink()}
        result, output = self.cli(vault=False)
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertTrue(all(f["page"] == "wiki/a.md" for f in output["findings"]))
        after = {str(p.relative_to(self.vault)): p.read_bytes() for p in self.vault.rglob("*") if p.is_file() and not p.is_symlink()}
        self.assertEqual(before, after)
        self.assertEqual(outside.read_text(), "secret")
        (self.root / "config.json").write_text("{")
        result, _ = self.cli()
        self.assertNotEqual(result.returncode, 0)

    def test_page_and_finding_caps(self):
        with mock.patch.object(maintenance, "MAX_PAGES", 1):
            with self.assertRaisesRegex(ValueError, "page limit"):
                maintenance.scan(self.vault)
        with mock.patch.object(maintenance, "MAX_FINDINGS", 1):
            with self.assertRaisesRegex(ValueError, "findings limit"):
                maintenance.report(self.vault)

    def test_invalid_inputs_and_limits(self):
        for args in (("--limit", "0"), ("--limit", "101"), ("--offset", "1"), ("--scope", "wiki/../x"),
                     ("--page", "wiki/index.md"), ("--expected-snapshot", "x"), ("--type", "other"), ("--severity", "error")):
            with self.subTest(args=args):
                result, _ = self.cli(*args)
                self.assertNotEqual(result.returncode, 0)
        self.write("large.md", "a" * (256 * 1024 + 1))
        result, output = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("limit", output["error"])


if __name__ == "__main__":
    unittest.main()
