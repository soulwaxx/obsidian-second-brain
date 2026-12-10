#!/usr/bin/env python3
"""Test the Copilot CLI adapter against the real connect framework in a temporary HOME."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import connect as connect_module  # noqa: E402
import connect_adapters  # noqa: E402
from connect_adapters import copilot_cli  # noqa: E402
from test_connect import ConnectCase, snapshot  # noqa: E402

LAUNCHER = str(ROOT / "scripts/obsidian-second-brain.mjs")
BLOCK_START = "<!-- obsidian-second-brain:start -->"
BLOCK_END = "<!-- obsidian-second-brain:end -->"
OVERRIDES = ("COPILOT_HOME", "OBSIDIAN_VAULT_PATH")


class CopilotCase(ConnectCase):
    def setUp(self):
        super().setUp()
        self.registry[:] = ["connect_adapters.copilot_cli"]
        environ = self.enterContext(mock.patch.dict(os.environ))
        for name in OVERRIDES:
            environ.pop(name, None)
        self.cli_dir = self.home / ".copilot"
        self.skills = self.cli_dir / "skills"

    def written(self, before):
        """Paths under HOME that differ from a snapshot, as files only."""
        after = snapshot(self.home, self.config.parent)
        return {path for path in after if before.get(path) != after[path] and after[path][0] != "dir"}

    def skill_paths(self, root):
        return {str(root / rel) for rel in connect_module.skill_sources()}

    def user_json(self, path, entry_key):
        return json.loads(path.read_text(encoding="utf-8"))[entry_key]["obsidian-wiki"]

    def doctor_state(self, name):
        return self.status()["agents"][name]

    def preview_with(self, env, *agents, extra=()):
        code, out, err = self.run_cli(*agents, *extra, "--json", env=env)
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def apply_with(self, env, *agents, extra=()):
        planned = self.preview_with(env, *agents, extra=extra)
        code, out, err = self.run_cli(*agents, *extra, "--apply", "--confirm", planned["planHash"], "--json", env=env)
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def remove_with(self, env, *agents):
        return self.apply_with(env, *agents, extra=("--remove",))


class CopilotCliTests(CopilotCase):
    def test_detection_is_by_the_configuration_directory_only(self):
        def detected():
            listed = json.loads(self.run_cli("--json")[1])
            return {item["name"]: item["detected"] for item in listed["agents"]}

        self.assertEqual(detected(), {"copilot-cli": False})
        self.cli_dir.mkdir()
        self.assertEqual(detected(), {"copilot-cli": True})
        # COPILOT_HOME replaces ~/.copilot; a stray ~/.copilot no longer counts.
        elsewhere = self.root / "elsewhere"
        listed = json.loads(self.run_cli("--json", env={"COPILOT_HOME": str(elsewhere)})[1])
        self.assertFalse({item["name"]: item["detected"] for item in listed["agents"]}["copilot-cli"])
        elsewhere.mkdir()
        listed = json.loads(self.run_cli("--json", env={"COPILOT_HOME": str(elsewhere)})[1])
        self.assertTrue({item["name"]: item["detected"] for item in listed["agents"]}["copilot-cli"])
        by_name = {item["name"]: item for item in listed["agents"]}
        self.assertEqual(by_name["copilot-cli"]["verification"], "fixture-tested (live-unverified)")
        self.assertEqual(by_name["copilot-cli"]["mechanism"], "MCP entry + rules block + skill copies")

    def test_preview_lists_every_file_and_writes_nothing_else(self):
        before = snapshot(self.home, self.config.parent, self.vault)
        planned = self.preview("copilot-cli")
        self.assertEqual(before, snapshot(self.home, self.config.parent, self.vault))
        paths = {item["path"] for item in planned["plan"]["files"]}
        self.assertEqual(paths, {str(self.cli_dir / "mcp-config.json"), str(self.cli_dir / "copilot-instructions.md"),
                                 str(self.manifest), *self.skill_paths(self.skills)})
        self.assertTrue(all(item["op"] == "create" for item in planned["plan"]["files"]))
        self.assertEqual(planned["snippets"], [])  # user-level rules are written, so nothing to print
        self.assertTrue(any("wiki_batch_apply" in note for note in planned["notes"]))
        notes = " ".join(planned["notes"])
        self.assertIn("also covers VS Code", notes)
        self.assertIn("Dock or Finder", notes)
        self.apply("copilot-cli")
        written = {str(path) for path in self.written(before)}
        self.assertEqual(written, paths)  # nothing else under HOME, the config directory or the vault
        self.assertEqual(snapshot(self.vault), {k: v for k, v in before.items() if k.startswith(str(self.vault))})

    def test_entry_rules_and_skills(self):
        self.apply("copilot-cli")
        config = json.loads((self.cli_dir / "mcp-config.json").read_text(encoding="utf-8"))
        self.assertEqual(list(config), ["mcpServers"])
        self.assertEqual(config["mcpServers"]["obsidian-wiki"], {
            "type": "local", "command": str(self.node),
            "args": [LAUNCHER, "mcp", "--tools", "all"],
            "env": {"PYTHON": sys.executable, "OBSIDIAN_AGENT_CONFIG": str(self.config)},
            "tools": ["*"]})
        self.assertTrue(Path(config["mcpServers"]["obsidian-wiki"]["args"][0]).is_absolute())
        rules = (self.cli_dir / "copilot-instructions.md").read_text(encoding="utf-8")
        self.assertTrue(rules.startswith(BLOCK_START + "\n"))  # no front matter: the user-level file is plain Markdown
        self.assertTrue(rules.endswith(BLOCK_END + "\n"))
        self.assertIn("never edit vault files directly", rules)
        sources = connect_module.skill_sources()
        copied = {str(path.relative_to(self.skills)) for path in self.skills.rglob("*") if path.is_file()}
        self.assertEqual(copied, set(sources))
        self.assertTrue(all((self.skills / rel).read_bytes() == data for rel, data in sources.items()))
        self.assertFalse((self.skills / "wiki/scripts").exists())
        self.assertFalse((self.home / "Library").exists())  # no VS Code profile files are touched

    def test_default_config_entry_has_only_the_interpreter_in_env(self):
        default = self.home / ".config/obsidian-second-brain/properties.json"
        default.parent.mkdir(parents=True)
        default.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "OSB_NODE": str(self.node)}), \
                mock.patch.object(connect_adapters, "REGISTRY", self.registry):
            os.environ.pop("OBSIDIAN_AGENT_CONFIG", None)
            self.assertEqual(connect_module.config_file_path(), default)
            code, out, err = self.default_run("copilot-cli", "--json")
            self.assertEqual(code, 0, out + err)
            plan = json.loads(out)
            code, out, err = self.default_run("copilot-cli", "--apply", "--confirm", plan["planHash"], "--json")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(self.user_json(self.cli_dir / "mcp-config.json", "mcpServers")["env"],
                             {"PYTHON": sys.executable})
        self.assertTrue((default.parent / "connect-manifest.json").exists())

    def default_run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = connect_module.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_copilot_home_moves_every_target(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        env = {"COPILOT_HOME": str(elsewhere)}
        planned = self.preview_with(env, "copilot-cli")
        self.assertEqual({item["path"] for item in planned["plan"]["files"]},
                         {str(elsewhere / "mcp-config.json"), str(elsewhere / "copilot-instructions.md"), str(self.manifest),
                          *self.skill_paths(elsewhere / "skills")})
        self.apply_with(env, "copilot-cli")
        self.assertFalse(self.cli_dir.exists())
        self.assertEqual(self.user_json(elsewhere / "mcp-config.json", "mcpServers")["type"], "local")
        self.remove_with(env, "copilot-cli")
        self.assertEqual(list(elsewhere.iterdir()), [])  # connect created only files, and removed them again

    def test_existing_config_is_preserved_and_removal_restores_it(self):
        self.cli_dir.mkdir()
        original = {
            "mcpServers": {
                "playwright": {"type": "local", "command": "npx", "args": ["@playwright/mcp@latest"], "env": {}, "tools": ["*"]},
                "context7": {"type": "http", "url": "https://mcp.context7.com/mcp", "headers": {"CONTEXT7_API_KEY": "$KEY"}, "tools": ["resolve-library-id"]},
            },
        }
        config = self.cli_dir / "mcp-config.json"
        config.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
        instructions = self.cli_dir / "copilot-instructions.md"
        instructions.write_text("# My Copilot rules\n\n- Prefer small diffs.\n", encoding="utf-8")
        (self.cli_dir / "settings.json").write_text('{\n  // my settings\n  "theme": "dark"\n}\n', encoding="utf-8")
        (self.cli_dir / "skills/mine").mkdir(parents=True)
        (self.cli_dir / "skills/mine/SKILL.md").write_text("---\nname: mine\ndescription: x\n---\n", encoding="utf-8")
        before = snapshot(self.cli_dir)
        self.apply("copilot-cli")
        merged = json.loads(config.read_text(encoding="utf-8"))
        for name, value in original["mcpServers"].items():
            self.assertEqual(merged["mcpServers"][name], value)
        self.assertIn("obsidian-wiki", merged["mcpServers"])
        self.assertTrue(instructions.read_text(encoding="utf-8").startswith("# My Copilot rules\n\n- Prefer small diffs.\n\n" + BLOCK_START))
        after = snapshot(self.cli_dir)
        for untouched in ("settings.json", "skills/mine/SKILL.md"):
            self.assertEqual(before[str(self.cli_dir / untouched)], after[str(self.cli_dir / untouched)])
        # A repeat apply plans nothing and writes nothing, not even the manifest.
        settled = snapshot(self.home, self.config.parent)
        again = self.apply("copilot-cli")
        self.assertTrue(all(item["op"] == "unchanged" for item in again["plan"]["files"]))
        self.assertEqual(settled, snapshot(self.home, self.config.parent))
        # Removal restores everything but our entries.
        self.apply("copilot-cli", extra=("--remove",))
        self.assertEqual(json.loads(config.read_text(encoding="utf-8")), original)
        self.assertEqual(instructions.read_text(encoding="utf-8"), "# My Copilot rules\n\n- Prefer small diffs.\n")
        self.assertEqual(snapshot(self.cli_dir, mtimes=False)[str(self.cli_dir / "settings.json")][0], before[str(self.cli_dir / "settings.json")][0])
        self.assertEqual(sorted(path.name for path in self.skills.iterdir()), ["mine"])
        self.assertFalse(self.manifest.exists())

    def test_conflicting_entry_is_refused_with_the_snippet(self):
        self.cli_dir.mkdir()
        (self.cli_dir / "mcp-config.json").write_text('{"mcpServers": {"obsidian-wiki": {"type": "local", "command": "mine", "args": [], "tools": ["*"]}}}\n', encoding="utf-8")
        before = snapshot(self.home, self.config.parent)
        refused = self.refused("copilot-cli")
        refusal = refused["refusals"][0]
        self.assertEqual((refusal["agent"], refusal["code"]), ("copilot-cli", "entry-differs"))
        self.assertIn('"tools"', refusal["snippet"])
        self.assertEqual(before, snapshot(self.home, self.config.parent))

    def test_concurrent_edit_after_the_preview_is_refused(self):
        self.cli_dir.mkdir()
        config = self.cli_dir / "mcp-config.json"
        config.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        planned = self.preview("copilot-cli")
        config.write_text('{"mcpServers": {"other": {"command": "x", "args": [], "tools": ["*"]}}}\n', encoding="utf-8")
        before = snapshot(self.home, self.config.parent)
        code, out, err = self.run_cli("copilot-cli", "--apply", "--confirm", planned["planHash"], "--json")
        self.assertEqual(code, 1, out)
        self.assertEqual(json.loads(out)["code"], "stale-plan")
        self.assertEqual(before, snapshot(self.home, self.config.parent))

    def test_doctor_reports_the_connection_and_stale_skill_copies(self):
        self.cli_dir.mkdir()
        self.assertEqual(self.doctor_state("copilot-cli")["state"], "absent")
        self.assertTrue(self.doctor_state("copilot-cli")["detected"])
        self.apply("copilot-cli")
        state = self.doctor_state("copilot-cli")
        self.assertEqual((state["state"], state["reasons"], state["verification"]), ("connected", [], "fixture-tested (live-unverified)"))
        (self.skills / "wiki-save/SKILL.md").write_text("customized\n", encoding="utf-8")
        (self.skills / "wiki-ingest/SKILL.md").unlink()
        state = self.doctor_state("copilot-cli")
        self.assertEqual(state["state"], "stale")
        self.assertEqual({reason["code"] for reason in state["reasons"]}, {"skill-modified", "skill-missing"})
        # An entry edited after connect is reported too.
        config = self.cli_dir / "mcp-config.json"
        edited = json.loads(config.read_text(encoding="utf-8"))
        edited["mcpServers"]["obsidian-wiki"]["args"][0] = "/old/place/scripts/obsidian-second-brain.mjs"
        config.write_text(json.dumps(edited), encoding="utf-8")
        self.assertIn("mcp-entry-modified", {reason["code"] for reason in self.doctor_state("copilot-cli")["reasons"]})


class NoAgentProcessTests(CopilotCase):
    def test_connect_runs_no_copilot_or_code_binary_and_leaves_the_vault_alone(self):
        shims = self.root / "shims"
        shims.mkdir()
        log = self.root / "shim.log"
        for name in ("copilot", "code", "code-insiders", "git", "npx", "curl"):
            shim = shims / name
            shim.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 97\n', encoding="utf-8")
            shim.chmod(0o755)
        vault_before = snapshot(self.vault)
        env = {"PATH": f"{shims}:/usr/bin:/bin"}
        self.assertEqual(self.run_cli("--json", env=env)[0], 0)
        self.apply_with(env, "copilot-cli")
        self.remove_with(env, "copilot-cli")
        self.assertFalse(log.exists(), log.read_text() if log.exists() else "")
        self.assertEqual(vault_before, snapshot(self.vault))


def adapter_names():
    adapters, errors = connect_module.load_adapters(strict=False)
    assert not errors, errors
    return [adapter.name for adapter in adapters]


class AdapterContractTests(unittest.TestCase):
    def test_copilot_cli_is_the_only_copilot_adapter(self):
        self.assertEqual([name for name in adapter_names() if name.startswith("copilot-")], ["copilot-cli"])
        self.assertEqual(copilot_cli.ADAPTER.name, "copilot-cli")
        self.assertEqual(copilot_cli.ADAPTER.mcp.key_path, ("mcpServers",))
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            self.assertEqual(copilot_cli.copilot_home(home, {}), home / ".copilot")
            self.assertEqual(copilot_cli.copilot_home(home, {"COPILOT_HOME": ""}), home / ".copilot")
            self.assertEqual(copilot_cli.copilot_home(home, {"COPILOT_HOME": "/x"}), Path("/x"))


if __name__ == "__main__":
    unittest.main()
