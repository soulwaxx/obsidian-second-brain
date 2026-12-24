import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts/obsidian-second-brain.mjs"


class CatalogSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        (self.vault / "wiki/topic").mkdir(parents=True)
        for name in ("a.md", "b.md"):
            (self.vault / "wiki/topic" / name).write_text("---\ntype: note\n---\nCoffee evidence\n")
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}))
        self.env = {**os.environ, "HOME": str(self.root), "OBSIDIAN_AGENT_CONFIG": str(self.config),
                    "OBSIDIAN_VAULT_PATH": "", "PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"}

    def call(self, *args):
        return subprocess.run(["node", str(LAUNCHER), *args], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=30)

    def tool(self, operation, params):
        result = self.call("--pi-tool", operation, json.dumps(params))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_cli_and_tool_catalog_without_index_or_after_search_miss(self):
        before = {p.relative_to(self.vault): p.read_bytes() for p in self.vault.rglob("*") if p.is_file()}
        cli = self.call("catalog", "--vault", str(self.vault), "--prefix", "wiki/topic", "--limit", "1", "--json")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        first = json.loads(cli.stdout)
        self.assertEqual(first["paths"], ["wiki/topic/a.md"])
        tool = self.tool("catalog", {"prefix": "wiki/topic", "limit": 1})
        self.assertTrue(tool["ok"])
        self.assertEqual(tool["payload"], first)
        next_page = self.tool("catalog", {"prefix": "wiki/topic", **first["continuation"]})
        self.assertEqual(next_page["payload"]["paths"], ["wiki/topic/b.md"])
        self.assertIsNone(next_page["payload"]["continuation"])
        self.assertFalse((self.vault / ".vault-meta").exists())
        self.assertEqual(before, {p.relative_to(self.vault): p.read_bytes() for p in self.vault.rglob("*") if p.is_file()})
        build = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)],
                               capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(build.returncode, 0, build.stderr)
        miss = self.tool("search", {"query": "absentneedlezzzz", "hybrid": False})
        self.assertEqual(miss["payload"]["results"], [])
        self.assertEqual(self.tool("catalog", {"prefix": "wiki/topic"})["payload"]["paths"],
                         ["wiki/topic/a.md", "wiki/topic/b.md"])

    def test_explicit_vault_preserves_trailing_space_for_cli_pi_and_mcp(self):
        plain = self.root / "fixture"
        spaced = self.root / "fixture "
        for vault, name in ((plain, "plain.md"), (spaced, "spaced.md")):
            (vault / "wiki").mkdir(parents=True)
            (vault / "wiki" / name).write_text("page")
        for vault, expected in ((plain, "wiki/plain.md"), (spaced, "wiki/spaced.md")):
            cli = self.call("catalog", "--vault", str(vault), "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            payload = json.loads(cli.stdout)
            self.assertEqual(payload["paths"], [expected])
            for transport in ("--pi-tool", "--mcp-tool-read"):
                result = self.call(transport, "catalog", json.dumps({"vault": str(vault)}))
                self.assertEqual(result.returncode, 0, result.stderr)
                response = json.loads(result.stdout)
                self.assertTrue(response["ok"], response)
                self.assertEqual(response["payload"], payload)

    def test_validation_snapshot_and_selection(self):
        self.assertEqual(self.tool("catalog", {"prefix": "wiki/../secret"})["code"], "invalid-catalog")
        self.assertEqual(self.tool("catalog", {"offset": 1})["code"], "invalid-catalog")
        self.assertEqual(self.tool("catalog", {"limit": True})["code"], "invalid-request")
        self.assertEqual(self.tool("catalog", {"unexpected": 1})["code"], "invalid-request")
        first = self.tool("catalog", {"limit": 1})["payload"]
        (self.vault / "wiki" / "new.md").write_text("new")
        self.assertEqual(self.tool("catalog", first["continuation"])["code"], "catalog-changed")
        self.config.write_text("invalid json")
        self.assertEqual(self.tool("catalog", {})["code"], "invalid-config")
        self.assertTrue(self.tool("catalog", {"vault": str(self.vault)})["ok"])
        cli = self.call("catalog", "--vault", str(self.vault), "--config", str(self.config), "--json")
        self.assertNotEqual(cli.returncode, 0)
        self.assertEqual(json.loads(cli.stdout)["code"], "invalid-catalog")

    def test_maximum_encoded_response_fits_launcher(self):
        for i in range(100):
            (self.vault / "wiki" / (f"{i:03d}" + "é" * 80 + ".md")).write_text("x")
        result = self.call("--pi-tool", "catalog", json.dumps({"limit": 100}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(len(result.stdout.encode()), 64 * 1024)
        parsed = json.loads(result.stdout)
        self.assertTrue(parsed["ok"], parsed)
        self.assertIsNotNone(parsed["payload"]["continuation"])


if __name__ == "__main__":
    unittest.main()
