"""Named vault profiles: one selection rule for the CLI, MCP server, hook, Pi extension and Pi Roam adapter, and
setup, connect, doctor and child processes under it. Everything runs in a temporary HOME."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"
LAUNCHER = ROOT / "scripts/obsidian-second-brain.mjs"
HOOK = ROOT / "hooks/wiki-session.sh"
NODE = shutil.which("node")
CODE = re.compile(r"profile-(?:conflict|missing|invalid)")
PAGE = "---\ntype: note\n---\n\n# Marker\n"


class ProfileTest(unittest.TestCase):
    """Two vaults: A is selected by properties.json, B by profiles/work.json."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.config_dir = self.home / ".config/obsidian-second-brain"
        self.profiles = self.config_dir / "profiles"
        self.profiles.mkdir(parents=True)
        self.a, self.b = self.vault("a"), self.vault("b")
        self.default_file = self.write_config(self.config_dir / "properties.json", vaultPath=str(self.a))
        self.work_file = self.write_config(self.profiles / "work.json", vaultPath=str(self.b))
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("OBSIDIAN_", "OSB_")) and key != "PYTHON"}
        self.env.update(HOME=str(self.home), XDG_STATE_HOME=str(self.root / "state"), PYTHON=sys.executable,
                        PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_GLOBAL=os.devnull)

    def vault(self, name: str) -> Path:
        vault = self.root / name
        (vault / "wiki").mkdir(parents=True)
        (vault / ".obsidian").mkdir()
        (vault / "wiki" / f"marker-{name}.md").write_text(PAGE)
        return vault

    def write_config(self, path: Path, **values: object) -> Path:
        path.write_text(json.dumps(values))
        return path

    def run_command(self, argv: list[object], env: dict[str, str] | None = None, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run([str(item) for item in argv], env={**self.env, **(env or {})}, input=stdin, text=True,
                              capture_output=True, timeout=90, cwd=self.root)

    def cli(self, *args: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return self.run_command([sys.executable, CLI, *args], env)

    def mcp_catalog(self, env: dict[str, str], option: list[str]) -> str:
        """The answer to one wiki_catalog call, or what the server printed instead of starting."""
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wiki_catalog", "arguments": {}}}]
        process = subprocess.Popen([NODE, str(LAUNCHER), "mcp", *option], env={**self.env, **env}, cwd=self.root, text=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        answers: dict[int, str] = {}
        try:
            for request in requests:
                try:
                    process.stdin.write(json.dumps(request) + "\n")
                    process.stdin.flush()
                except BrokenPipeError:
                    break
                if "id" in request:
                    line = process.stdout.readline()
                    if not line:
                        break
                    answers[request["id"]] = line
        finally:
            _, stderr = process.communicate(timeout=60)
        return answers.get(2, stderr)

    def cli_json(self, *args: object, env: dict[str, str] | None = None) -> dict:
        result = self.cli(*args, "--json", env=env)
        return json.loads(result.stdout)


@unittest.skipUnless(NODE, "node is required")
class SelectionTableTest(ProfileTest):
    """Every client selects the same vault, or refuses with the same code."""

    def code_of(self, text: str) -> str | None:
        codes = set(CODE.findall(text))
        self.assertLessEqual(len(codes), 1, text)
        return codes.pop() if codes else None

    def vaults_in(self, text: str) -> set[str]:
        """The vaults a client named as the selected one, or listed pages of."""
        named = {name for name, vault in (("a", self.a), ("b", self.b)) if f"Configured Obsidian wiki: {vault}/wiki" in text}
        return named | set(re.findall(r"marker-([ab])\.md", text))

    def outcome(self, code: str | None, vaults: set[str]) -> str:
        if code:
            self.assertEqual(vaults, set(), code)
            return code
        self.assertEqual(len(vaults), 1, vaults)
        return vaults.pop()

    def run_cli(self, env: dict[str, str], option: list[str]) -> str:
        report = self.cli_json(*option, "doctor", env=env)
        if "error" in report and "code" in report:  # refused before doctor could run
            return self.outcome(self.code_of(report["error"]), set())
        search = self.cli(*option, "search", "marker", "--json", env=env)
        code = self.code_of(report["config"]["error"] or "")
        self.assertEqual(code, self.code_of(search.stdout + search.stderr), search.stdout + search.stderr)
        vault = report["vault"]
        return self.outcome(code, {name for name, path in (("a", self.a), ("b", self.b)) if vault == str(path)})

    def run_mcp(self, env: dict[str, str], option: list[str]) -> str:
        text = self.mcp_catalog(env, option)
        return self.outcome(self.code_of(text), self.vaults_in(text))

    def run_hook(self, env: dict[str, str]) -> str:
        start = self.run_command(["bash", HOOK, "start"], env)
        code = self.code_of(start.stdout)
        if code:
            for vault in (self.a, self.b):
                event = {"tool_name": "Write", "cwd": str(self.root),
                         "tool_input": {"file_path": str(vault / "wiki/new.md"), "content": PAGE}}
                denied = self.run_command(["bash", HOOK, "prewrite"], env, json.dumps(event)).stdout
                self.assertEqual((self.code_of(denied), '"deny"' in denied), (code, True), denied)
        return self.outcome(code, self.vaults_in(start.stdout))

    def run_adapters(self, env: dict[str, str]) -> dict[str, str]:
        targets = [str(self.a / "wiki/new.md"), str(self.b / "wiki/new.md")]
        result = self.run_command([NODE, ROOT / "tests/profile-adapters.mjs",
                                   json.dumps({"targets": targets, "cwd": str(self.root)})], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        outcomes = {}
        for client, seen in json.loads(result.stdout).items():
            self.assertFalse(seen.get("off"), f"{client} turned itself off: {env}")
            code = self.code_of(seen["context"])
            if code:  # every wiki write is refused, with the code
                self.assertEqual([self.code_of(write) for write in seen["writes"]], [code, code], seen["writes"])
                self.assertEqual(self.code_of(seen["catalog"]), code, seen["catalog"])
            else:
                self.assertEqual(self.code_of(json.dumps(seen)), None, seen)
            outcomes[client] = self.outcome(code, self.vaults_in(seen["context"] + seen["catalog"]))
        return outcomes

    def check(self, expected: str, env: dict[str, str] | None = None, option: str | None = None) -> None:
        env = env or {}
        arguments = [] if option is None else ["--profile", option]
        got = {"cli": self.run_cli(env, arguments), "mcp": self.run_mcp(env, arguments)}
        if option is None:  # the hook, Pi and Pi Roam have no option: they take the variable
            got["hook"] = self.run_hook(env)
            got.update(self.run_adapters(env))
        self.assertEqual(got, dict.fromkeys(got, expected))

    def table(self, cases: list[tuple]) -> None:
        for label, expected, env, *option in cases:
            with self.subTest(label):
                self.check(expected, env, *option)

    def test_agreeing_selections(self) -> None:
        link = self.root / "link-b"
        link.symlink_to(self.b)
        config_link = self.root / "work-link.json"
        config_link.symlink_to(self.work_file)
        work = {"OBSIDIAN_AGENT_PROFILE": "work"}
        self.table([
            ("nothing selected", "a", {}),
            ("blank variable", "a", {"OBSIDIAN_AGENT_PROFILE": "  "}),
            ("config variable only", "b", {"OBSIDIAN_AGENT_CONFIG": str(self.work_file)}),
            ("blank variable, config variable", "b", {"OBSIDIAN_AGENT_PROFILE": "", "OBSIDIAN_AGENT_CONFIG": str(self.work_file)}),
            ("vault override only", "b", {"OBSIDIAN_VAULT_PATH": str(self.b)}),
            ("variable", "b", work),
            ("reserved default", "a", {"OBSIDIAN_AGENT_PROFILE": "default"}),
            ("option", "b", {}, "work"),
            ("option default", "a", {}, "default"),
            ("option and variable agree", "b", work, "work"),
            ("config variable agrees", "b", {**work, "OBSIDIAN_AGENT_CONFIG": str(self.work_file)}),
            ("config variable agrees through a symlink", "b", {**work, "OBSIDIAN_AGENT_CONFIG": str(config_link)}),
            ("vault override agrees through a symlink", "b", {**work, "OBSIDIAN_VAULT_PATH": str(link)}),
        ])

    def test_symlinked_profile_file_selects_its_target(self) -> None:
        shared = self.root / "shared.json"
        self.work_file.rename(shared)
        self.work_file.symlink_to(shared)
        self.table([("symlinked profile", "b", {"OBSIDIAN_AGENT_PROFILE": "work"}),
                    ("target named", "b", {"OBSIDIAN_AGENT_PROFILE": "work", "OBSIDIAN_AGENT_CONFIG": str(shared)})])

    def test_two_profiles_may_select_one_vault(self) -> None:
        self.write_config(self.profiles / "again.json", vaultPath=str(self.b))
        self.table([("second name", "b", {"OBSIDIAN_AGENT_PROFILE": "again"})])

    def test_conflicting_selections(self) -> None:
        self.write_config(self.profiles / "side.json", vaultPath=str(self.a))
        work = {"OBSIDIAN_AGENT_PROFILE": "work"}
        self.table([
            ("option against variable", "profile-conflict", {"OBSIDIAN_AGENT_PROFILE": "side"}, "work"),
            ("config variable names another file", "profile-conflict", {**work, "OBSIDIAN_AGENT_CONFIG": str(self.default_file)}),
            ("vault override names another vault", "profile-conflict", {**work, "OBSIDIAN_VAULT_PATH": str(self.a)}),
            ("option, vault override", "profile-conflict", {"OBSIDIAN_VAULT_PATH": str(self.a)}, "work"),
        ])

    def test_missing_and_invalid_selections(self) -> None:
        (self.profiles / "broken.json").write_text("{")
        self.write_config(self.profiles / "novault.json", sync={"owner": "obsidian-git"})
        self.table([
            ("missing", "profile-missing", {"OBSIDIAN_AGENT_PROFILE": "nope"}),
            ("missing, vault override set", "profile-missing", {"OBSIDIAN_AGENT_PROFILE": "nope", "OBSIDIAN_VAULT_PATH": str(self.b)}),
            ("missing option", "profile-missing", {}, "nope"),
            ("invalid JSON", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "broken"}),
            ("no vaultPath", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "novault"}),
            ("a path is no name", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "../work"}),
            ("uppercase is no name", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "Work"}),
            ("trailing newline is no name", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "work\n"}),
            ("invalid option", "profile-invalid", {}, "a/b"),
        ])

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a directory this user cannot read")
    def test_unreadable_profiles_directory_is_not_missing(self) -> None:
        self.profiles.chmod(0)
        self.addCleanup(self.profiles.chmod, 0o700)
        self.table([("unreadable", "profile-invalid", {"OBSIDIAN_AGENT_PROFILE": "work"})])
        report = self.cli_json("doctor")
        self.assertIn("cannot list", report["profiles"]["error"])


class ProfileNameTest(ProfileTest):
    """The launcher, hook and TypeScript adapters find a profile's file without Python, to read its saved interpreter:
    all take the same file for each value of the variable in profile-names.json, and none for a value that is no name."""

    def wrapper(self, label: str) -> str:
        path = self.root / f"python-{label}"
        path.write_text(f'#!/bin/sh\necho {label} >>"{self.root}/used"\nexec "{sys.executable}" "$@"\n')
        path.chmod(0o755)
        return str(path)

    @unittest.skipUnless(NODE, "node is required")
    def test_every_implementation_takes_the_same_file(self) -> None:
        del self.env["PYTHON"]
        vectors = json.loads((ROOT / "tests/profile-names.json").read_text(encoding="utf-8"))
        request = json.dumps({"targets": [str(self.a / "wiki/new.md")], "cwd": str(self.root)})
        clients = {"hook": ["bash", HOOK, "start"], "launcher": [NODE, LAUNCHER, "--pi-tool", "catalog", "{}"],
                   "adapters": [NODE, ROOT / "tests/profile-adapters.mjs", request]}
        for value, relative in vectors:
            # Where a looser rule would look, a file saves an interpreter that must not run.
            used = relative or f"profiles/{value}.json"
            file = self.config_dir / used
            if relative is None and file.exists():
                file = None  # a case-insensitive filesystem: "Work" is work.json
            files = {self.default_file: "default", self.work_file: "work"}
            if file and file not in files:
                files[file] = "named" if relative else "decoy"
            for path, label in files.items():
                self.write_config(path, vaultPath=str(self.b), python=self.wrapper(label))
            expected = {files[self.config_dir / relative]} if relative else set()
            for client, argv in clients.items():
                with self.subTest(value=value, client=client):
                    (self.root / "used").unlink(missing_ok=True)
                    result = self.run_command(argv, {"OBSIDIAN_AGENT_PROFILE": value})
                    ran = (self.root / "used").read_text().split() if (self.root / "used").exists() else []
                    self.assertEqual(set(ran), expected, result.stdout + result.stderr)
                    self.assertEqual("profile-invalid" in result.stdout + result.stderr, relative is None,
                                     result.stdout + result.stderr)


class SetupConnectDoctorTest(ProfileTest):
    def preview(self, *args: object, env: dict[str, str] | None = None) -> dict:
        report = self.cli_json(*args, env=env)
        self.assertIn("planHash", report, report)
        return report

    def test_setup_creates_a_profile_only_after_its_plan_hash(self) -> None:
        target = self.profiles / "new.json"
        vault = self.root / "created"
        args = ("--profile", "new", "setup", "--vault", vault, "--configure", "--sync-owner", "none")
        human = self.cli(*args)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn(f"OBSIDIAN_AGENT_PROFILE=new OBSIDIAN_AGENT_CONFIG={target} obsidian-second-brain setup", human.stdout)
        plan = self.preview(*args)
        self.assertFalse(target.exists() or vault.exists(), "a preview writes nothing")
        before = self.default_file.read_bytes()
        applied = self.cli(*args, "--apply", "--confirm", plan["planHash"])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertEqual(json.loads(target.read_text())["vaultPath"], str(vault))
        self.assertEqual(self.default_file.read_bytes(), before)
        again = self.cli(*args)
        self.assertIn("No changes planned.", again.stdout, again.stderr)
        # The same selection from the variable, and no selection afterwards: setup made no switch.
        self.assertIn("No changes planned.", self.cli(*args[2:], env={"OBSIDIAN_AGENT_PROFILE": "new"}).stdout)
        self.assertEqual(self.cli_json("doctor")["vault"], str(self.a))

    def test_only_configure_goes_on_with_a_missing_profile(self) -> None:
        refused = self.cli("--profile", "new", "setup", "--vault", self.a)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("profile-missing", refused.stderr)
        conflict = self.cli("--profile", "new", "setup", "--vault", self.a, "--configure", "--sync-owner", "obsidian-git",
                            env={"OBSIDIAN_VAULT_PATH": str(self.b)})
        self.assertIn("profile-conflict", conflict.stderr)
        self.assertFalse((self.profiles / "new.json").exists())

    def test_doctor_lists_profiles_and_the_reason_for_the_active_one(self) -> None:
        self.write_config(self.profiles / "broken.json", vaultPath=str(self.b), secretSetting="do-not-print", features=3)
        (self.profiles / "Not-A-Name.json").write_text("{}")
        (self.profiles / "default.json").write_text("{}")
        report = self.cli_json("doctor", env={"OBSIDIAN_AGENT_PROFILE": "work"})
        section = report["profiles"]
        self.assertEqual(section["active"], {"name": "work", "source": "OBSIDIAN_AGENT_PROFILE", "config": str(self.work_file)})
        self.assertEqual([(item["name"], item["vault"], item["valid"], item["code"]) for item in section["entries"]],
                         [("default", str(self.a), True, None), ("broken", str(self.b), False, "profile-invalid"),
                          ("work", str(self.b), True, None)])
        self.assertNotIn("do-not-print", json.dumps(report))
        sources = [({}, (), "default", "default"), ({}, ("--profile", "work"), "work", "--profile"),
                   ({"OBSIDIAN_AGENT_CONFIG": str(self.work_file)}, (), "work", "OBSIDIAN_AGENT_CONFIG")]
        for env, option, name, source in sources:
            with self.subTest(source):
                active = self.cli_json(*option, "doctor", env=env)["profiles"]["active"]
                self.assertEqual((active["name"], active["source"]), (name, source))
        human = self.cli("--profile", "work", "doctor").stdout
        self.assertIn("Active profile: work (from --profile)", human)
        self.assertIn(f"Profile work: valid (vault {self.b}; {self.work_file})", human)

    def test_doctor_without_profiles_has_no_section(self) -> None:
        shutil.rmtree(self.profiles)
        self.assertNotIn("profiles", self.cli_json("doctor"))
        self.assertNotIn("Profile", self.cli("doctor").stdout)

    def test_printed_commands_select_the_same_profile_in_a_fresh_shell(self) -> None:
        actions = self.cli_json("--profile", "work", "doctor")["readiness"]["nextActions"]
        commands = [action for action in actions if action["argv"]]
        self.assertTrue(commands, actions)
        for action in commands:
            self.assertEqual(action["env"]["OBSIDIAN_AGENT_PROFILE"], "work", action)
            self.assertEqual(action["env"]["OBSIDIAN_AGENT_CONFIG"], str(self.work_file), action)
        self.write_config(self.work_file, vaultPath=str(self.b), features={"autoCommit": True})
        error = self.cli("--profile", "work", "catalog", "--vault", self.b).stderr
        self.assertIn("preview its removal with:", error)
        self.assertIn(f"OBSIDIAN_AGENT_PROFILE=work OBSIDIAN_AGENT_CONFIG={self.work_file} ", error)

    def apply(self, *args: object, env: dict[str, str] | None = None) -> None:
        plan = self.preview("connect", *args, env=env)
        done = self.cli("connect", *args, "--apply", "--confirm", plan["planHash"], env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def run_action(self, action: dict) -> subprocess.CompletedProcess:
        return self.run_command(action["argv"], action["env"])

    def test_the_reconnect_offered_for_a_deleted_profile_works(self) -> None:
        (self.home / ".codex").mkdir()
        self.apply("codex", "--profile", "work")
        self.work_file.unlink()
        for env in ({}, {"OBSIDIAN_AGENT_PROFILE": "work"}):
            with self.subTest(env):
                report = self.cli_json("doctor", env=env)
                action = next(item for item in report["connect"]["nextActions"] if item["code"] == "reconnect-agent")
                preview = self.run_action(action)
                self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
                self.assertIn("--remove", action["argv"])
        plan = re.search(r"\b[0-9a-f]{64}\b", preview.stdout).group(0)
        done = self.run_command([*action["argv"], "--apply", "--confirm", plan], action["env"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("reconnect-agent", [item["code"] for item in self.cli_json("doctor")["connect"]["nextActions"]])

    def test_a_manifest_left_in_profiles_before_profiles_keeps_working(self) -> None:
        (self.home / ".codex").mkdir()
        before = {"OBSIDIAN_AGENT_CONFIG": str(self.work_file)}
        self.apply("codex", env=before)
        legacy = self.profiles / "connect-manifest.json"
        (self.config_dir / "connect-manifest.json").rename(legacy)  # where 0390b08 wrote it
        self.assertEqual(self.cli_json("connect", env=before)["agents"][0]["state"], "connected")
        report = self.cli_json("doctor", env=before)
        self.assertEqual(report["connect"]["agents"]["codex"]["state"], "connected")
        self.assertEqual([item["name"] for item in report["profiles"]["entries"]], ["default", "work"])
        self.assertIn("profile-invalid", self.cli("--profile", "connect-manifest", "catalog", "--vault", self.b).stderr)
        # With a profile selected, that connection is named with its removal instead of looking foreign.
        for reasons in (self.cli_json("--profile", "work", "connect")["agents"][0]["reasons"],
                        self.cli_json("--profile", "work", "doctor")["connect"]["agents"]["codex"]["reasons"]):
            self.assertEqual([reason["code"] for reason in reasons], ["legacy-connection"])
            self.assertIn("connect codex --remove", reasons[0]["detail"])
        for force in ((), ("--force",)):
            refused = self.cli_json("connect", "codex", "--profile", "work", *force)
            self.assertEqual(refused["code"], "legacy-connection", refused)
        command = refused["error"].rpartition(": ")[2].replace(" obsidian-second-brain connect", f" '{sys.executable}' '{CLI}' connect")
        removal = self.run_command(["bash", "-c", command])
        self.assertEqual(removal.returncode, 0, command + removal.stdout + removal.stderr)
        plan = re.search(r"\b[0-9a-f]{64}\b", removal.stdout).group(0)
        done = self.run_command(["bash", "-c", f"{command} --apply --confirm {plan}"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.apply("codex", "--profile", "work")
        self.assertEqual(self.cli_json("doctor")["connect"]["agents"]["codex"]["state"], "connected")

    def test_a_manifest_beside_a_custom_config_is_not_taken_over_by_a_profile(self) -> None:
        (self.home / ".codex").mkdir()
        (self.root / "custom").mkdir()
        custom = self.write_config(self.root / "custom/own.json", vaultPath=str(self.a))
        before = {"OBSIDIAN_AGENT_CONFIG": str(custom)}
        self.apply("codex", env=before)
        toml = (self.home / ".codex/config.toml").read_text()
        refused = self.cli_json("connect", "codex", "--profile", "work")
        self.assertIn("error", refused)
        self.assertEqual((self.home / ".codex/config.toml").read_text(), toml)
        self.assertFalse((self.config_dir / "connect-manifest.json").exists())
        self.assertIn("profile-conflict", self.cli("connect", "codex", "--profile", "work", env=before).stderr)
        self.apply("codex", "--remove", env=before)
        self.apply("codex", "--profile", "work")

    def test_doctor_with_a_vault_keeps_the_profile_code(self) -> None:
        report = self.cli_json("doctor", "--vault", self.b, env={"OBSIDIAN_AGENT_PROFILE": "gone"})
        text = json.dumps(report["readiness"])
        self.assertIn("profile-missing", text)
        self.assertNotIn("config-invalid", text)
        self.assertNotIn("repair-config", text)

    def test_connect_pins_a_profile_in_one_manifest_and_removes_it(self) -> None:
        (self.home / ".codex").mkdir()
        (self.home / ".config/opencode").mkdir()
        self.write_config(self.profiles / "side.json", vaultPath=str(self.a))
        manifest = self.config_dir / "connect-manifest.json"

        def apply(*args: object, env: dict[str, str] | None = None) -> None:
            plan = self.preview("connect", *args, env=env)
            done = self.cli("connect", *args, "--apply", "--confirm", plan["planHash"], env=env)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        apply("codex", "--profile", "work")
        apply("opencode", env={"OBSIDIAN_AGENT_PROFILE": "side"})
        records = json.loads(manifest.read_text())["agents"]
        self.assertEqual({name: (record["pinnedProfile"], record["pinnedConfig"]) for name, record in records.items()},
                         {"codex": ("work", str(self.work_file)), "opencode": ("side", str(self.profiles / "side.json"))})
        toml = (self.home / ".codex/config.toml").read_text()
        self.assertIn('OBSIDIAN_AGENT_PROFILE = "work"', toml)
        self.assertIn(str(self.work_file), toml)
        self.assertEqual(list(self.profiles.glob("connect*")), [])
        report = self.cli_json("doctor")
        self.assertEqual([item["name"] for item in report["profiles"]["entries"]], ["default", "side", "work"])
        self.assertEqual({name: report["connect"]["agents"][name]["state"] for name in records},
                         {"codex": "connected", "opencode": "connected"})
        (self.profiles / "side.json").unlink()
        report = self.cli_json("doctor")
        self.assertEqual([reason["code"] for reason in report["connect"]["agents"]["opencode"]["reasons"]],
                         ["pinned-config-missing"])
        # One removal, from any selection, takes what each profile's connect wrote.
        apply("codex", "opencode", "--remove")
        self.assertFalse(manifest.exists() and json.loads(manifest.read_text())["agents"])
        self.assertNotIn("obsidian", (self.home / ".codex/config.toml").read_text()
                         if (self.home / ".codex/config.toml").exists() else "")


class BrokenMidSessionTest(ProfileTest):
    """A selection that breaks after a write was allowed is still reported where the write ends."""

    def event(self, vault: Path) -> str:
        return json.dumps({"tool_name": "Write", "cwd": str(self.root), "session_id": "s", "tool_use_id": "t",
                           "tool_input": {"file_path": str(vault / "wiki/new.md"), "content": "no frontmatter\n"}})

    def allowed_write(self, vault: Path, env: dict[str, str]) -> None:
        first = self.run_command(["bash", HOOK, "prewrite"], env, self.event(vault))
        self.assertEqual((first.returncode, '"deny"' in first.stdout), (0, False), first.stdout + first.stderr)
        (vault / "wiki/new.md").write_text("no frontmatter\n")

    def hook(self, env: dict[str, str], *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return self.run_command(["bash", HOOK, *args], env, stdin)

    def stop(self, env: dict[str, str], active: bool) -> dict:
        result = self.hook(env, "stop", stdin=json.dumps({"session_id": "s", "hook_event_name": "Stop", "stop_hook_active": active}))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}")

    def test_invalid_profile_with_its_vault_is_handled_like_a_broken_default_config(self) -> None:
        for name, env, config, vault in (("default", {}, self.default_file, self.a),
                                         ("profile", {"OBSIDIAN_AGENT_PROFILE": "work"}, self.work_file, self.b)):
            with self.subTest(name):
                self.allowed_write(vault, env)
                self.write_config(config, vaultPath=str(vault), features={"guard": "x"})
                after = self.hook(env, "postwrite", stdin=self.event(vault))
                self.assertIn("wiki write was not finalized", after.stdout, after.stderr)
                self.assertEqual(self.stop(env, False).get("decision"), "block")
                self.assertNotIn("decision", self.stop(env, True))
                recover = self.hook(env, "stop", "--recover-owner", "s")
                self.assertEqual(recover.returncode, 1, recover.stdout + recover.stderr)
                self.assertEqual(self.hook(env, "finalize").returncode, 1)
        # The broken profile refuses the other vault's wiki too, which a broken default config does not.
        denied = self.hook({"OBSIDIAN_AGENT_PROFILE": "work"}, "prewrite", stdin=self.event(self.a)).stdout
        self.assertIn('"deny"', denied)
        self.assertIn("profile-invalid", denied)

    def test_refused_profile_without_a_vault_reports_without_blocking_a_stop(self) -> None:
        content = self.work_file.read_bytes()
        for code, env in (("profile-missing", {}), ("profile-conflict", {"OBSIDIAN_VAULT_PATH": str(self.a)})):
            with self.subTest(code):
                env = {"OBSIDIAN_AGENT_PROFILE": "work", **env}
                self.work_file.write_bytes(content)
                self.allowed_write(self.b, {"OBSIDIAN_AGENT_PROFILE": "work"})
                if code == "profile-missing":
                    self.work_file.unlink()
                after = self.hook(env, "postwrite", stdin=self.event(self.b))
                self.assertIn(code, after.stdout, after.stderr)
                for active in (False, True):
                    report = self.stop(env, active)
                    self.assertNotIn("decision", report)
                    self.assertIn(code, report.get("systemMessage", ""))
                for args in (("stop", "--recover-owner", "s"), ("finalize",)):
                    result = self.hook(env, *args)
                    self.assertEqual((result.returncode, code in result.stderr), (1, True), result.stderr)

    def test_name_only_python_calls_blank_is_reported_at_session_start(self) -> None:
        start = self.hook({"OBSIDIAN_AGENT_PROFILE": "\u00a0", "LC_ALL": "C"}, "start")
        self.assertIn("profile-invalid", start.stdout, start.stderr)

    @unittest.skipUnless(NODE, "node is required")
    def test_pi_and_roam_report_a_broken_profile_when_the_run_ends(self) -> None:
        content = self.work_file.read_text()
        broken = json.dumps({"vaultPath": str(self.b), "features": {"guard": "x"}})
        for code, replacement in (("profile-missing", None), ("profile-invalid", broken)):
            for client in ("pi", "roam"):
                with self.subTest(code=code, client=client):
                    self.work_file.write_text(content)
                    self.forget_writes()
                    seen = self.adapter(client, {"file": str(self.work_file), "content": replacement}, ["session_shutdown"])
                    if client == "pi":
                        notes = "\n".join(seen["notes"])
                        self.assertIn("obsidian convergence check failed", notes)
                        self.assertIn(code, notes)
                        continue
                    answer = seen["ended"]["answer"]
                    # Without a vault it is a warning; with one the run continues once so the agent is told.
                    self.assertEqual("block" == answer.get("decision"), replacement is not None, answer)
                    self.assertIn(code, answer.get("reason" if replacement else "systemMessage", ""), answer)

    def forget_writes(self) -> None:
        """Vault B as before the previous run: no page, log or retained capture."""
        for name in ("wiki/new.md", "wiki/log.md"):
            (self.b / name).unlink(missing_ok=True)
        for directory in (self.b / ".vault-meta", self.root / "state"):
            shutil.rmtree(directory, ignore_errors=True)

    def adapter(self, client: str, change: dict, end: list[str]) -> dict:
        """One run of Pi or Roam: a write into vault B, then the change, then the run's end."""
        request = {"targets": [str(self.b / "wiki/new.md")], "cwd": str(self.root), "content": PAGE, "clients": [client],
                   "change": change, "end": end}
        result = self.run_command([NODE, ROOT / "tests/profile-adapters.mjs", json.dumps(request)],
                                  {"OBSIDIAN_AGENT_PROFILE": "work"})
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)[client]
        self.assertEqual(seen["writes"], ["allowed"])
        return seen

    @unittest.skipUnless(NODE, "node is required")
    def test_pi_finalizes_the_vault_written_before_the_profile_moved(self) -> None:
        content = self.work_file.read_text()
        moved = {"file": str(self.work_file), "content": json.dumps({"vaultPath": str(self.a)})}
        # With the write's result delivered, and with it lost so that the run's end recovers the capture.
        for end in (["tool_result", "agent_end", "session_shutdown"], ["agent_end", "session_shutdown"]):
            with self.subTest(end=end[0]):
                self.work_file.write_text(content)
                self.forget_writes()
                seen = self.adapter("pi", moved, end)
                self.assertEqual([note for note in seen["notes"] if "failed" in note], [])
                self.assertIn("new", (self.b / "wiki/log.md").read_text())
                pending = self.run_command([sys.executable, ROOT / "scripts/wiki_lifecycle.py", "pending", "--vault", self.b])
                self.assertEqual(pending.stdout.strip(), "clean", pending.stderr)


class ReviewedScriptTest(ProfileTest):
    """Scripts run directly with --config keep the profile rule."""

    def script(self, name: str, *args: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        result = self.run_command([sys.executable, ROOT / "scripts" / name, *args], env)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_batch_refuses_a_conflicting_or_missing_profile_before_writing(self) -> None:
        bundle = self.root / "bundle.json"
        bundle.write_text(json.dumps({"version": 1, "operations": [
            {"path": "wiki/batched.md", "expectedHash": None, "content": PAGE}]}))
        inspect = self.script("wiki_batch.py", "inspect", "--vault", self.a, "--config", self.default_file, bundle)
        plan = json.loads(inspect.stdout)["planHash"]
        apply = ("apply", "--vault", self.a, "--config", self.default_file, bundle, "--plan-hash", plan)
        again = ("inspect", "--vault", self.a, "--config", self.default_file, bundle)
        for args, code in ((apply, "profile-conflict"), (again, "profile-conflict"),
                           (("recover", "--vault", self.a, "0" * 32), "profile-missing"),
                           (("rollback", "--vault", self.a, "0" * 32), "profile-missing")):
            with self.subTest(args[0]):
                result = self.script("wiki_batch.py", *args,
                                     env={"OBSIDIAN_AGENT_PROFILE": "work" if code == "profile-conflict" else "gone"})
                self.assertEqual((result.returncode, code in result.stderr), (1, True), result.stderr)
        gone = ("apply", "--vault", self.a, "--config", self.profiles / "gone.json", bundle, "--plan-hash", plan)
        result = self.script("wiki_batch.py", *gone, env={"OBSIDIAN_AGENT_PROFILE": "gone"})
        self.assertEqual((result.returncode, "profile-missing" in result.stderr), (1, True), result.stderr)
        self.assertFalse((self.a / "wiki/batched.md").exists())
        agreeing = self.script("wiki_batch.py", *apply, env={"OBSIDIAN_AGENT_PROFILE": "default"})
        self.assertEqual(agreeing.returncode, 0, agreeing.stderr)

    def test_semantic_refresh_connect_recall_and_evaluation_refuse_cleanly(self) -> None:
        env = {"OBSIDIAN_AGENT_PROFILE": "work"}
        for command in ("start", "run"):
            with self.subTest(command):
                result = self.script("semantic_refresh.py", command, "--vault", self.a, "--config", self.default_file, env=env)
                self.assertEqual((result.returncode, "profile-conflict" in result.stderr), (1, True), result.stderr)
                agreeing = self.script("semantic_refresh.py", command, "--vault", self.b, "--config", self.work_file, env=env)
                self.assertEqual(agreeing.returncode, 0, agreeing.stderr)
        connect = self.script("connect.py", env={"OBSIDIAN_AGENT_PROFILE": "gone"})
        self.assertEqual((connect.returncode, "profile-missing" in connect.stderr), (1, True), connect.stderr)
        answer = self.script("connect.py", "--json", env={"OBSIDIAN_AGENT_PROFILE": "gone"})
        self.assertEqual(json.loads(answer.stdout)["code"], "profile-missing")
        recall = self.script("auto_recall.py", "--vault", self.a, "--config", self.default_file, env=env)
        self.assertEqual((recall.returncode, recall.stdout, "profile-conflict" in recall.stderr), (0, "", True), recall.stderr)


class InheritanceTest(ProfileTest):
    @unittest.skipUnless(NODE, "node is required")
    def test_processes_started_for_a_profile_option_inherit_it(self) -> None:
        log = self.root / "spawned"
        wrapper = self.root / "python-wrapper"
        wrapper.write_text(f'#!/bin/sh\nprintf "%s %s\\n" "${{OBSIDIAN_AGENT_PROFILE-unset}}" "$*" >>"{log}"\n'
                           f'exec "{sys.executable}" "$@"\n')
        wrapper.chmod(0o755)
        answer = self.mcp_catalog({"PYTHON": str(wrapper)}, ["--profile=work"])
        self.assertIn("marker-b.md", answer)
        spawned = log.read_text().splitlines()
        self.assertTrue(any("pi_wiki_tools.py catalog" in line for line in spawned), spawned)
        self.assertEqual({line.split()[0] for line in spawned}, {"work"}, spawned)

    def test_recall_and_snapshot_run_under_the_selected_profile(self) -> None:
        self.write_config(self.work_file, vaultPath=str(self.b), features={"autoRecall": {"enabled": True}})
        (self.b / "wiki/zebrafish.md").write_text("---\ntype: note\n---\n\n# Zebrafish husbandry\n\nZebrafish husbandry notes.\n")
        env = {"OBSIDIAN_AGENT_PROFILE": "work"}
        self.assertEqual(self.cli("--profile", "work", "build", "--vault", self.b).returncode, 0)
        recall = self.run_command(["bash", HOOK, "recall"], env, json.dumps({"prompt": "zebrafish husbandry"}))
        self.assertIn("wiki/zebrafish.md", recall.stdout, recall.stderr)
        start = self.run_command(["bash", HOOK, "bash-pre"], env, json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": f"echo x > {self.b}/wiki/zebrafish.md"}, "cwd": str(self.root),
             "session_id": "s"}))
        self.assertNotIn("profile-", start.stdout + start.stderr)

    def test_reviewed_batch_from_the_option_applies_under_the_variable(self) -> None:
        bundle = self.root / "bundle.json"
        bundle.write_text(json.dumps({"version": 1, "operations": [
            {"path": "wiki/batched.md", "expectedHash": None, "content": PAGE}]}))
        plan = self.cli_json("--profile", "work", "batch-inspect", "--bundle", bundle)
        done = self.cli("batch-apply", "--bundle", bundle, "--plan-hash", plan["planHash"],
                        env={"OBSIDIAN_AGENT_PROFILE": "work"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue((self.b / "wiki/batched.md").is_file())
        self.assertFalse((self.a / "wiki/batched.md").exists())

    def test_profile_removed_mid_session_refuses_the_next_write(self) -> None:
        env = {"OBSIDIAN_AGENT_PROFILE": "work"}
        event = json.dumps({"tool_name": "Write", "cwd": str(self.root), "session_id": "s", "tool_use_id": "t",
                            "tool_input": {"file_path": str(self.b / "wiki/new.md"), "content": PAGE}})
        first = self.run_command(["bash", HOOK, "prewrite"], env, event)
        self.assertNotIn('"deny"', first.stdout, first.stderr)
        self.work_file.unlink()
        after = self.run_command(["bash", HOOK, "prewrite"], env, event)
        self.assertIn("profile-missing", after.stdout)
        self.assertIn('"deny"', after.stdout)

    @unittest.skipUnless(NODE, "node is required")
    def test_profile_removed_mid_session_refuses_writes_in_pi_and_roam(self) -> None:
        content = self.work_file.read_bytes()
        for client in ("pi", "roam"):
            with self.subTest(client):
                self.work_file.write_bytes(content)
                request = {"targets": [str(self.b / "wiki/new.md")], "cwd": str(self.root), "remove": str(self.work_file),
                           "clients": [client]}
                result = self.run_command([NODE, ROOT / "tests/profile-adapters.mjs", json.dumps(request)],
                                          {"OBSIDIAN_AGENT_PROFILE": "work"})
                self.assertEqual(result.returncode, 0, result.stderr)
                seen = json.loads(result.stdout)[client]
                self.assertIn(f"{self.b}/wiki", seen["context"])
                self.assertIn("profile-missing", seen["writes"][0])

    @unittest.skipUnless(NODE, "node is required")
    def test_launcher_and_hook_read_the_saved_python_of_the_profile(self) -> None:
        log = self.root / "saved"
        wrapper = self.root / "saved-python"
        wrapper.write_text(f'#!/bin/sh\necho "$*" >>"{log}"\nexec "{sys.executable}" "$@"\n')
        wrapper.chmod(0o755)
        self.write_config(self.work_file, vaultPath=str(self.b), python=str(wrapper))
        del self.env["PYTHON"]
        env = {"OBSIDIAN_AGENT_PROFILE": "work"}
        for argv in ([NODE, LAUNCHER, "--pi-tool", "catalog", "{}"], ["bash", HOOK, "start"]):
            with self.subTest(argv[0] == NODE and "launcher" or "hook"):
                log.unlink(missing_ok=True)
                result = self.run_command(argv, env)
                self.assertIn("marker-b.md" if argv[0] == NODE else f"{self.b}/wiki", result.stdout, result.stderr)
                self.assertTrue(log.exists(), "the saved interpreter was not used")


if __name__ == "__main__":
    unittest.main()
