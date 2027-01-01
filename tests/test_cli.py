import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki" / "coffee.md").write_text(
            "# Coffee Notes\n\nEspresso beans and careful roasting.\n", encoding="utf-8"
        )
        self.config = self.root / "properties.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "unrelated": {"keep": True}}), encoding="utf-8")
        env = os.environ.copy()
        env["HOME"] = str(self.root / "empty-home")
        env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        env.pop("OBSIDIAN_VAULT_PATH", None)
        self.env = env

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(CLI), *args], cwd=cwd or self.root,
            env=self.env, text=True, capture_output=True,
        )

    @unittest.skipIf(os.geteuid() == 0, "root can read every directory")
    def test_doctor_and_search_report_a_vault_they_may_not_read(self):
        # Before Python 3.14, pathlib's is_dir() and similar checks raise PermissionError.
        drive = self.root / "drive"
        drive.mkdir()
        vault = self.vault.rename(drive / "vault")
        for locked in (drive, vault):
            for args in (("doctor",), ("doctor", "--quick"), ("search", "coffee")):
                with self.subTest(locked=locked.name, args=args):
                    locked.chmod(0)
                    try:
                        result = self.run_cli(*args, "--vault", str(vault), "--json")
                    finally:
                        locked.chmod(0o700)
                    self.assertNotIn("Traceback", result.stderr)
                    report = json.loads(result.stdout)
                    if args[0] == "doctor":
                        self.assertEqual(report["readiness"]["reason"], "vault-missing" if locked == drive else "wiki-missing")
                    else:
                        self.assertEqual(report["freshness"], "unavailable")

    @unittest.skipIf(os.geteuid() == 0, "root can read every directory")
    def test_doctor_reports_a_lifecycle_directory_it_may_not_read(self):
        meta = self.vault / ".vault-meta"
        (meta / "lifecycle").mkdir(parents=True)
        meta.chmod(0)
        try:
            result = self.run_cli("doctor", "--vault", str(self.vault), "--json")
        finally:
            meta.chmod(0o700)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("lifecycle-state-unreadable", result.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root can read every directory")
    def test_doctor_reports_a_connect_manifest_it_may_not_read(self):
        private = self.root / "private"
        private.mkdir()
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(private / "properties.json")
        private.chmod(0)
        try:
            result = self.run_cli("doctor", "--vault", str(self.vault), "--json")
        finally:
            private.chmod(0o700)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("manifest-invalid", result.stdout)

    def test_help_names_every_command(self):
        tools = json.loads((ROOT / "scripts/wiki-tools.json").read_text(encoding="utf-8"))
        commands = [c for tool in tools["tools"] for c in tool["cli"]] + [c for entry in tools["cliOnly"] for c in entry["commands"]]
        shown = self.run_cli("--help").stdout
        for command in {name.split()[0] for name in commands} | {"mcp"}:
            self.assertRegex(shown, rf"(?<![\w-]){re.escape(command)}(?![\w-])")
        epilog = shown.split("commands with their own options")[1]
        for command in ("maintenance", "evidence", "changes", "review", "source-review", "export", "okf-upgrade"):
            self.assertRegex(epilog, rf"(?m)^  {command} ")

    def test_search_limit_never_claims_that_nothing_matches(self):
        self.assertEqual(self.run_cli("build").returncode, 0)
        negative = self.run_cli("search", "espresso", "--limit", "-3", "--json")
        self.assertEqual((negative.returncode, json.loads(negative.stdout)["code"]), (2, "invalid-arguments"))
        none = json.loads(self.run_cli("search", "espresso", "--limit", "0", "--json").stdout)
        self.assertEqual((none["results"], none["reason"]), ([], "limit is 0, so no results were requested"))
        missed = json.loads(self.run_cli("search", "zzzabsent", "--json").stdout)
        self.assertIn("no indexed matches", missed["reason"])
        for limit in ("1", "1000"):
            found = json.loads(self.run_cli("search", "espresso", "--limit", limit, "--json").stdout)
            self.assertEqual([item["path"] for item in found["results"]], ["wiki/coffee.md"])

    def test_doctor_json_is_read_only_and_reports_ready_state(self):
        before = sorted(str(path.relative_to(self.vault)) for path in self.vault.rglob("*"))
        result = self.run_cli("doctor", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["vault"], str(self.vault.resolve()))
        self.assertTrue(report["config"]["valid"])
        self.assertFalse(report["readiness"]["diagnostics"]["retrieval"]["indexExists"])
        self.assertFalse(report["readiness"]["diagnostics"]["lifecycle"]["pending"])
        self.assertEqual(before, sorted(str(path.relative_to(self.vault)) for path in self.vault.rglob("*")))
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_doctor_flags_unsupported_python_in_json_text_and_exit_status(self):
        # Exercise diagnostics/exit behavior with simulated versions, not support
        # for running the package under those interpreters.
        launcher = (
            "import runpy, sys; from pathlib import Path; "
            "sys.path.insert(0, str(Path(sys.argv[1]).parent)); "
            "namespace = runpy.run_path(sys.argv.pop(1)); "
            "sys.version_info = tuple(map(int, sys.argv.pop(1).split('.'))); "
            "sys.version = '.'.join(map(str, sys.version_info)); "
            "raise SystemExit(namespace['main']())"
        )
        for version, supported in (("3.9.6", False), ("3.11.14", False),
                                   ("3.12.0", True), ("3.15.0", True)):
            with self.subTest(version=version):
                result = subprocess.run(
                    [sys.executable, "-c", launcher, str(CLI), version, "doctor", "--json"],
                    cwd=self.root, env=self.env, text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0 if supported else 1, result.stderr)
                dependencies = json.loads(result.stdout)["dependencies"]
                self.assertEqual(dependencies["python"], version)
                self.assertEqual(dependencies["pythonMinimum"], "3.12")
                self.assertIs(dependencies["pythonSupported"], supported)
                if supported:
                    self.assertIsNone(dependencies["pythonError"])
                else:
                    self.assertIn("Python 3.12 or newer", dependencies["pythonError"])
        text = subprocess.run(
            [sys.executable, "-c", launcher, str(CLI), "3.11.14", "doctor"],
            cwd=self.root, env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(text.returncode, 1, text.stderr)
        self.assertIn("Python 3.12 or newer", text.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_vault_override_selection_matches_hook_despite_conflicting_default(self):
        default = Path(self.env["HOME"]) / ".config/obsidian-second-brain/properties.json"
        default.parent.mkdir(parents=True)
        wrong_vault = self.root / "wrong-vault"
        (wrong_vault / "wiki").mkdir(parents=True)
        default.write_text(json.dumps({"vaultPath": str(wrong_vault)}))
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        report = self.run_cli("doctor", "--json")
        self.assertEqual(report.returncode, 0, report.stderr)
        selected = json.loads(report.stdout)
        self.assertEqual(selected["vault"], str(self.vault.resolve()))
        self.assertEqual(selected["config"]["path"], str(self.config))
        hook = subprocess.run(
            ["bash", str(ROOT / "hooks/wiki-session.sh"), "start"],
            cwd=self.root, env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)
        self.assertIn(f"Configured Obsidian wiki: {selected['vault']}/wiki", hook.stdout)
        self.assertIn(f"Selected Obsidian integration config: {self.config}", hook.stdout)
        self.assertNotIn(str(wrong_vault), hook.stdout)
        # Startup may only build the derived BM25 cache of the selected vault (retrievalRefresh self-heal).
        cache = self.vault / ".vault-meta/retrieval"
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file() and cache not in p.parents})
        self.assertEqual([p.name for p in (self.vault / ".vault-meta").iterdir()], ["retrieval"])
        self.assertFalse((wrong_vault / ".vault-meta").exists())

    def test_locator_and_doctor_agree_on_relative_tilde_and_symlink_config_paths(self):
        home = Path(self.env["HOME"])
        home.mkdir(parents=True)
        (home / "properties.json").write_bytes(self.config.read_bytes())
        (self.root / "linked-properties.json").symlink_to(self.config)
        for raw, expected in (("properties.json", self.config),
                              ("./properties.json", self.config),
                              ("~/properties.json", home / "properties.json"),
                              ("linked-properties.json", self.root / "linked-properties.json")):
            with self.subTest(config=raw):
                self.env["OBSIDIAN_AGENT_CONFIG"] = raw
                result = self.run_cli("doctor", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                selected = json.loads(result.stdout)["config"]["path"]
                # Relative paths anchor to the process's physical cwd, while
                # an absolute HOME spelling and the config symlink stay lexical.
                if not raw.startswith("~/"):
                    expected = expected.parent.resolve() / expected.name
                self.assertEqual(selected, str(expected))
                hook = subprocess.run(
                    ["bash", str(ROOT / "hooks/wiki-session.sh"), "start"],
                    cwd=self.root, env=self.env, text=True, capture_output=True,
                )
                self.assertEqual(hook.returncode, 0, hook.stderr)
                self.assertIn(f"Selected Obsidian integration config: {selected} (", hook.stdout)
        # Only the derived BM25 cache may appear (startup self-heal); no lifecycle state.
        self.assertEqual([p.name for p in (self.vault / ".vault-meta").iterdir()], ["retrieval"])

    def test_source_record_prints_a_valid_record_for_a_file_or_hash_and_is_read_only(self):
        source = self.root / "evidence.txt"
        source.write_bytes(b"SYNTHETIC_EVIDENCE")
        digest = "sha256:" + hashlib.sha256(b"SYNTHETIC_EVIDENCE").hexdigest()
        before = sorted(str(path) for path in self.root.rglob("*"))
        from_file = self.run_cli("source-record", "--locator", "https://example.test/doc", "--source", str(source))
        from_hash = self.run_cli("source-record", "--locator", "https://example.test/doc", "--content-hash", digest)
        self.assertEqual((from_file.returncode, from_hash.returncode), (0, 0), from_file.stderr + from_hash.stderr)
        self.assertEqual(from_file.stdout, from_hash.stdout)
        record = json.loads(from_file.stdout)
        self.assertEqual((record["kind"], record["locator"], record["contentHash"], record["freshness"]),
                         ("source", "https://example.test/doc", digest, "unknown"))
        spec = importlib.util.spec_from_file_location("ledger_for_cli_test", ROOT / "scripts/evidence_ledger.py")
        ledger = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ledger)
        ledger.validate_record(record, expected_id=record["id"])
        self.assertEqual(record["id"], ledger.source_identity("https://example.test/doc", digest))
        self.assertEqual(sorted(str(path) for path in self.root.rglob("*")), before)

    def test_source_record_rejects_missing_conflicting_and_unrelated_arguments(self):
        source = self.root / "evidence.txt"
        source.write_bytes(b"x")
        digest = "sha256:" + "a" * 64
        cases = [("--source", str(source)), ("--locator", "https://example.test/doc"),
                 ("--locator", "https://example.test/doc", "--source", str(source), "--content-hash", digest),
                 ("--locator", "https://example.test/doc", "--content-hash", "sha256:xyz"),
                 ("--locator", "https://example.test/doc", "--source", str(self.root)),
                 ("--locator", "https://example.test/doc", "--content-hash", digest, "--vault", str(self.vault))]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli("source-record", *arguments, "--json")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["code"], "invalid-arguments")

    def test_source_record_runs_through_the_node_launcher(self):
        if shutil.which("node") is None:
            self.skipTest("node is not installed")
        result = subprocess.run(["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "source-record",
                                 "--locator", "https://example.test/doc", "--content-hash", "sha256:" + "a" * 64],
                                cwd=self.root, env={**self.env, "PYTHON": sys.executable}, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["kind"], "source")

    def test_search_from_arbitrary_cwd_requires_existing_index_no_build(self):
        indexer = ROOT / "scripts/bm25-index.py"
        built = subprocess.run([sys.executable, str(indexer), "build", "--vault", str(self.vault)], text=True, capture_output=True)
        self.assertEqual(built.returncode, 0, built.stderr)
        index = self.vault / ".vault-meta/retrieval/bm25.json"
        old_index = index.read_bytes()
        other = self.root / "elsewhere"
        other.mkdir()
        result = self.run_cli("search", "espresso", "--json", cwd=other)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["fallback"], "bm25", response)
        self.assertEqual(response["results"][0]["path"], "wiki/coffee.md")
        legacy = {key: value for key, value in response["results"][0].items()
                  if key not in {"sourceHash", "readRef"}}
        self.assertEqual({key: value for key, value in legacy.items() if key != "score"},
                         {"path": "wiki/coffee.md", "match": "bm25", "lineStart": 3,
                          "lineEnd": 3, "excerpt": "Espresso beans and careful roasting."})
        self.assertAlmostEqual(legacy["score"], 0.28768207245178085)
        self.assertGreaterEqual(response["results"][0]["lineStart"], 1)
        self.assertIn("Espresso", response["results"][0]["excerpt"])
        self.assertEqual(response["freshness"], "current-by-stat")
        reference = response["results"][0]["readRef"]
        self.assertEqual(reference["page"], "wiki/coffee.md")
        self.assertEqual(reference["expectedHash"], response["results"][0]["sourceHash"])
        focused = self.run_cli("read", "--json", "--vault", str(self.vault), "--page", reference["page"],
                               "--expected-hash", reference["expectedHash"], "--start", str(reference["start"]),
                               "--end", str(reference["end"]), cwd=other)
        self.assertEqual(focused.returncode, 0, focused.stderr)
        self.assertIn("Espresso", json.loads(focused.stdout)["text"])
        (self.vault / "wiki" / "new.md").write_text("new material\n", encoding="utf-8")
        stale = self.run_cli("search", "espresso", "--json", cwd=other)
        self.assertEqual(json.loads(stale.stdout)["freshness"], "stale")
        self.assertEqual(index.read_bytes(), old_index)

    def test_search_read_refs_preserve_current_and_dated_raw_views(self):
        dated = self.vault / "wiki/meeting-2026-05-12.md"
        dated.write_text("# Meeting 2026-05-12\ncurrent phrase and ~~historic phrase~~\n", encoding="utf-8")
        built = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)],
                               text=True, capture_output=True)
        self.assertEqual(built.returncode, 0, built.stderr)
        for query, expected_view, term in (("current phrase", "current", "current phrase"),
                                           ("meeting 2026-05-12", "raw", "historic phrase")):
            result = self.run_cli("search", query, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            hit = next(item for item in json.loads(result.stdout)["results"] if item["path"] == "wiki/meeting-2026-05-12.md")
            reference = hit["readRef"]
            self.assertEqual(reference["view"], expected_view)
            focused = self.run_cli("read", "--json", "--vault", str(self.vault), "--page", reference["page"],
                                   "--expected-hash", reference["expectedHash"], "--start", str(reference["start"]),
                                   "--end", str(reference["end"]), "--view", reference["view"])
            self.assertEqual(focused.returncode, 0, focused.stderr)
            self.assertIn(term, json.loads(focused.stdout)["text"])

    def test_doctor_reports_malformed_lifecycle_roots_as_structured_unavailable(self):
        state_path = self.vault / ".vault-meta/lifecycle/state.json"
        state_path.parent.mkdir(parents=True)
        for invalid in ([], None, 7, "broken"):
            with self.subTest(state=invalid):
                payload = json.dumps(invalid).encode()
                state_path.write_bytes(payload)
                result = self.run_cli("doctor", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["readiness"]["diagnostics"]["lifecycle"]["state"], "unavailable")
                self.assertIn("JSON object", report["readiness"]["diagnostics"]["lifecycle"]["error"])
                self.assertIn("cacheExclusions", report["readiness"]["diagnostics"])
                self.assertIn("retrieval", report["readiness"]["diagnostics"])
                self.assertEqual(state_path.read_bytes(), payload)

    def test_doctor_json_reports_malformed_config_shapes_without_crashing(self):
        for invalid in (
            {"vaultPath": str(self.vault), "features": []},
            {"vaultPath": str(self.vault), "features": "invalid"},
            {"vaultPath": str(self.vault), "features": {"retrievalRefresh": "false"}},
            {"vaultPath": []},
            [],
        ):
            with self.subTest(config=invalid):
                self.config.write_text(json.dumps(invalid), encoding="utf-8")
                result = self.run_cli("doctor", "--json")
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(result.stdout)
                self.assertFalse(report["config"]["valid"])
                self.assertTrue(report["config"]["error"])
                self.assertIn("retrieval", report["readiness"]["diagnostics"])
                if isinstance(invalid, dict) and isinstance(invalid.get("vaultPath"), str) and not isinstance(invalid.get("features"), dict):
                    self.assertIsNone(report["readiness"]["diagnostics"]["retrieval"]["automaticRefreshEnabled"])

    def test_doctor_reports_automatic_refresh_defaults_for_valid_feature_settings(self):
        for features, expected in (
            ("omitted", True),
            (None, True),
            ({}, True),
            ({"retrievalRefresh": True}, True),
            ({"retrievalRefresh": False}, False),
        ):
            with self.subTest(features=features):
                config = {"vaultPath": str(self.vault)}
                if features != "omitted":
                    config["features"] = features
                self.config.write_text(json.dumps(config), encoding="utf-8")
                result = self.run_cli("doctor", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertTrue(report["config"]["valid"], report)
                self.assertIs(expected, report["readiness"]["diagnostics"]["retrieval"]["automaticRefreshEnabled"])

    def test_blank_vault_override_falls_back_to_config_like_hook(self):
        self.env["OBSIDIAN_VAULT_PATH"] = ""
        doctor = self.run_cli("doctor", "--json")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertEqual(json.loads(doctor.stdout)["vault"], str(self.vault.resolve()))
        search = self.run_cli("search", "espresso", "--json")
        self.assertEqual(search.returncode, 0, search.stderr)
        self.assertEqual(json.loads(search.stdout)["vault"], str(self.vault.resolve()))
        hook = subprocess.run(
            ["bash", str(ROOT / "hooks/wiki-session.sh"), "start"], cwd=self.root,
            env=self.env, text=True, capture_output=True,
        )
        self.assertEqual(hook.returncode, 0, hook.stderr)
        self.assertIn(f"Configured Obsidian wiki: {self.vault.resolve()}/wiki", hook.stdout)

    def test_doctor_reports_pending_lifecycle_without_mutating_state(self):
        state_path = self.vault / ".vault-meta/lifecycle/state.json"
        state_path.parent.mkdir(parents=True)
        state = {"version": 1, "vault": str(self.vault.resolve()), "pending": {"wiki/unfinished.md": {"changed": True}}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        before = state_path.read_bytes()
        result = self.run_cli("doctor", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["readiness"]["diagnostics"]["lifecycle"]["pending"])
        self.assertEqual(report["readiness"]["diagnostics"]["lifecycle"]["count"], 1)
        self.assertEqual(state_path.read_bytes(), before)

    def test_doctor_and_search_freshness_match_case_insensitive_indexer_discovery(self):
        upper_page = self.vault / "wiki" / "Valid.MD"
        upper_page.write_text("# Valid page\n\nEspresso appears here.\n", encoding="utf-8")
        built = subprocess.run(
            [sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)],
            text=True, capture_output=True,
        )
        self.assertEqual(built.returncode, 0, built.stderr)
        doctor = self.run_cli("doctor", "--json")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        doctor_data = json.loads(doctor.stdout)
        self.assertTrue(doctor_data["readiness"]["diagnostics"]["retrieval"]["ready"], doctor_data)
        self.assertEqual(doctor_data["readiness"]["diagnostics"]["retrieval"]["freshness"], "current-by-hash")
        search = self.run_cli("search", "espresso", "--json")
        self.assertEqual(search.returncode, 0, search.stderr)
        search_data = json.loads(search.stdout)
        self.assertEqual(search_data["freshness"], "current-by-stat")
        self.assertEqual(search_data["results"][0]["path"], "wiki/Valid.MD")

    def test_freshness_matches_nonempty_tokenized_bm25_documents_read_only(self):
        empty_page = self.vault / "wiki" / "empty.MD"
        tokenless_page = self.vault / "wiki" / "tokenless.md"
        empty_page.write_text("", encoding="utf-8")
        tokenless_page.write_text("--- !!! ... ---\n", encoding="utf-8")
        index = self.vault / ".vault-meta/retrieval/bm25.json"

        def build_index(expected_count):
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)],
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"Indexed {expected_count} Markdown pages", result.stdout)

        def freshness_reports():
            doctor = self.run_cli("doctor", "--json")
            self.assertEqual(doctor.returncode, 0, doctor.stderr)
            search = self.run_cli("search", "espresso", "--json")
            self.assertEqual(search.returncode, 0, search.stderr)
            return json.loads(doctor.stdout), json.loads(search.stdout)

        def snapshot():
            return {
                path.relative_to(self.vault).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.vault.rglob("*") if path.is_file()
            }

        build_index(1)
        initial_index_time = index.stat().st_mtime_ns
        # Empty/tokenless pages newer than the index are not BM25 documents and
        # therefore do not make the index stale or contribute freshness mtimes.
        for page in (empty_page, tokenless_page):
            os.utime(page, ns=(initial_index_time + 3_000_000_000, initial_index_time + 3_000_000_000))
        before = snapshot()
        doctor, search = freshness_reports()
        self.assertTrue(doctor["readiness"]["diagnostics"]["retrieval"]["ready"], doctor)
        self.assertEqual(doctor["readiness"]["diagnostics"]["retrieval"]["freshness"], "current-by-hash")
        self.assertEqual(search["freshness"], "current-by-stat")
        self.assertEqual(snapshot(), before, "doctor/search must not write while ignoring tokenless pages")

        # Empty-to-nonempty changes alter the indexer's document set and remain stale.
        empty_page.write_text("newly tokenized material\n", encoding="utf-8")
        os.utime(empty_page, ns=(initial_index_time + 4_000_000_000, initial_index_time + 4_000_000_000))
        before = snapshot()
        doctor, search = freshness_reports()
        self.assertEqual(doctor["readiness"]["diagnostics"]["retrieval"]["freshness"], "stale")
        self.assertEqual(search["freshness"], "stale")
        self.assertEqual(snapshot(), before)

        # Rebuild with the now-nonempty page, then prove meaningful content changes stale.
        now = time.time_ns()
        os.utime(empty_page, ns=(now, now))
        os.utime(tokenless_page, ns=(now, now))
        build_index(2)
        built_index_time = index.stat().st_mtime_ns
        coffee = self.vault / "wiki" / "coffee.md"
        coffee.write_text("# Updated topic\n\nSubstantive different content.\n", encoding="utf-8")
        os.utime(coffee, ns=(built_index_time + 4_000_000_000, built_index_time + 4_000_000_000))
        before = snapshot()
        doctor, search = freshness_reports()
        self.assertEqual(doctor["readiness"]["diagnostics"]["retrieval"]["freshness"], "stale")
        self.assertEqual(search["freshness"], "stale")
        self.assertEqual(snapshot(), before)

        # A rebuilt index followed by removal of an indexed page is also stale.
        now = time.time_ns()
        os.utime(coffee, ns=(now, now))
        os.utime(empty_page, ns=(now, now))
        build_index(2)
        coffee.unlink()
        before = snapshot()
        doctor, search = freshness_reports()
        self.assertEqual(doctor["readiness"]["diagnostics"]["retrieval"]["freshness"], "stale")
        self.assertEqual(search["freshness"], "stale")
        self.assertEqual(snapshot(), before)

    def test_doctor_reports_negation_exposed_git_state_and_is_read_only(self):
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        subprocess.run(["git", "-C", str(self.vault), "config", "core.excludesFile", os.devnull], check=True)
        ignore = self.vault / ".gitignore"
        ignore.write_text(
            ".vault-meta/retrieval/\n.vault-meta/lifecycle/*\n!.vault-meta/lifecycle/state.json\n",
            encoding="utf-8",
        )
        before = ignore.read_bytes()
        result = self.run_cli("doctor", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["readiness"]["diagnostics"]["cacheExclusions"]["effective"], report["readiness"]["diagnostics"]["cacheExclusions"])
        self.assertIn("not effectively ignored", report["readiness"]["diagnostics"]["cacheExclusions"]["detail"])
        exposed = subprocess.run(
            ["git", "-C", str(self.vault), "check-ignore", "--no-index", "-q", "--", ".vault-meta/lifecycle/state.json"],
            check=False,
        )
        self.assertEqual(exposed.returncode, 1)
        self.assertEqual(ignore.read_bytes(), before)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_search_without_index_reports_fallback_without_creating_cache(self):
        result = self.run_cli("search", "espresso", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["fallback"], "navigation")
        self.assertEqual(response["results"], [])
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_json_failures_preserve_exit_codes_and_legacy_text_without_writes(self):
        bundle = self.root / "invalid-bundle.json"
        bundle.write_text("{}")
        cases = [
            (("search",), 2, "requires query terms"),
            (("doctor", "--as-of", "2026-01-01"), 2, "--as-of requires"),
            (("batch-inspect",), 2, "requires --bundle"),
            (("batch-apply",), 2, "requires --bundle"),
            (("batch-recover",), 2, "requires --batch-id"),
            (("batch-rollback",), 2, "requires --batch-id"),
            (("capture-inspect",), 2, "requires at least one --source"),
            (("capture-apply",), 2, "requires at least one --source"),
            (("batch-inspect", "--bundle", str(bundle)), 1, "version-1 object"),
            (("batch-apply", "--bundle", str(bundle)), 1, "version-1 object"),
            (("batch-recover", "--batch-id", "invalid"), 1, "invalid batch ID"),
            (("batch-rollback", "--batch-id", "invalid"), 1, "invalid batch ID"),
            (("capture-inspect", "--source", "relative.txt"), 1, "absolute paths"),
            (("capture-apply", "--source", "relative.txt"), 1, "absolute paths"),
        ]
        before = {path.relative_to(self.vault): (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in self.vault.rglob("*") if path.is_file()}
        for arguments, status, message in cases:
            for json_mode in (False, True):
                with self.subTest(arguments=arguments, json=json_mode):
                    result = self.run_cli(*arguments, *(["--json"] if json_mode else []))
                    self.assertEqual(result.returncode, status, result.stderr)
                    if json_mode:
                        self.assertEqual(result.stderr, "")
                        error = json.loads(result.stdout)
                        self.assertEqual(error["code"], "invalid-arguments" if status == 2 else "command-error")
                        self.assertIn(message, error["error"])
                    else:
                        self.assertEqual(result.stdout, "")
                        self.assertIn(message, result.stderr)
        self.assertEqual({path.relative_to(self.vault): (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in self.vault.rglob("*") if path.is_file()}, before)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_write_commands_report_invalid_config_as_json_or_legacy_text(self):
        self.config.write_text("{invalid")
        for command in ("batch-inspect", "batch-apply", "batch-recover", "batch-rollback",
                        "capture-inspect", "capture-apply"):
            with self.subTest(command=command):
                result = self.run_cli("--json", command)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                error = json.loads(result.stdout)
                self.assertEqual(error["code"], "command-error")
                self.assertIn("invalid selected integration config", error["error"])
                legacy = self.run_cli(command)
                self.assertEqual(legacy.returncode, 1)
                self.assertEqual(legacy.stdout, "")
                self.assertIn("invalid selected integration config", legacy.stderr)
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_explicit_vault_takes_precedence_and_bad_config_is_diagnosed(self):
        self.config.write_text("{bad", encoding="utf-8")
        alternate = self.root / "alternate"
        (alternate / "wiki").mkdir(parents=True)
        report = self.run_cli("doctor", "--json", "--vault", str(alternate))
        self.assertEqual(report.returncode, 1, report.stderr)
        data = json.loads(report.stdout)
        self.assertEqual(data["vault"], str(alternate.resolve()))
        self.assertFalse(data["config"]["valid"])


# One sample per option. A sample repeats the default, or is the false value, wherever the option has one.
OPTION_SAMPLES = {
    "vault": ["--vault", "/v"], "config": ["--config", "/c"], "limit": ["--limit", "10"], "offset": ["--offset", "0"],
    "prefix": ["--prefix", "wiki"], "expected-snapshot": ["--expected-snapshot", "s"], "start": ["--start", "0"],
    "end": ["--end", "0"], "section": ["--section", ""], "expected-hash": ["--expected-hash", ""], "view": ["--view", "raw"],
    "max-chars": ["--max-chars", "12000"], "cursor": ["--cursor", "0"], "filter-type": ["--filter-type", "Concept"],
    "filter-path": ["--filter-path", "wiki"], "filter-status": ["--filter-status", "stable"],
    "filter-project": ["--filter-project", "p"], "filter-date-from": ["--filter-date-from", "2026-01-01"],
    "filter-date-to": ["--filter-date-to", "2026-01-01"], "answer-window": ["--answer-window"], "hybrid": ["--hybrid"],
    "no-hybrid": ["--no-hybrid"], "semantic-chunks": ["--semantic-chunks"], "ollama-url": ["--ollama-url", ""],
    "ollama-model": ["--ollama-model", ""], "prompt-profile": ["--prompt-profile", "auto"], "timeout": ["--timeout", "0"],
    "batch-size": ["--batch-size", "0"], "batch-timeout": ["--batch-timeout", "0"], "probe-semantic": ["--probe-semantic"],
    "probe-filesystem": ["--probe-filesystem", ""], "as-of": ["--as-of", ""], "bundle": ["--bundle", ""],
    "plan-hash": ["--plan-hash", ""], "batch-id": ["--batch-id", ""], "authority": ["--authority", "wiki-page"],
    "source": ["--source", "a"], "page": ["--page", "wiki/a.md"], "adapter": ["--adapter", "eml"],
    "field": ["--field", "a"], "show-text": ["--show-text"], "selection": ["--selection", ""],
    "source-root": ["--source-root", ""], "locator": ["--locator", ""], "content-hash": ["--content-hash", ""],
    "root-id": ["--root-id", ""], "observation-id": ["--observation-id", ""], "allow-move": ["--allow-move"],
    "configure": ["--configure"], "apply": ["--apply"], "confirm": ["--confirm", ""],
    "sync-owner": ["--sync-owner", "none"], "python": ["--python", ""], "quick": ["--quick"],
    "skip-okf-upgrade": ["--skip-okf-upgrade"], "moved-from": ["--moved-from", "/old"],
    "replace-ownership-record": ["--replace-ownership-record"],
}
_FILTERS = "filter-type filter-path filter-status filter-project filter-date-from filter-date-to "
_EMBEDDING = "ollama-url ollama-model timeout "
# Invocation (command and the mode it is in) -> the options it accepts besides --json.
ACCEPTED_OPTIONS = {
    "setup --vault /v --apply": "vault configure apply confirm sync-owner python moved-from replace-ownership-record",
    "doctor": "vault config quick skip-okf-upgrade probe-semantic probe-filesystem",
    "doctor --probe-semantic": "vault config quick skip-okf-upgrade probe-semantic probe-filesystem " + _EMBEDDING,
    "search q": "vault config limit hybrid no-hybrid prompt-profile answer-window " + _FILTERS + _EMBEDDING,
    "read --vault /v --page wiki/a.md": "vault page expected-hash section start end view max-chars cursor",
    "outline --vault /v --page wiki/a.md": "vault page expected-hash limit offset",
    "catalog --vault /v": "vault prefix limit offset expected-snapshot",
    "build": "vault config semantic-chunks",
    "build --semantic-chunks": "vault config semantic-chunks prompt-profile batch-size batch-timeout " + _EMBEDDING,
    "evidence-report": "vault config as-of",
    "batch-inspect": "vault config bundle authority",
    "batch-apply": "vault config bundle authority plan-hash",
    "batch-recover": "vault config batch-id",
    "batch-rollback": "vault config batch-id",
    "capture-inspect --adapter eml": "vault config source page adapter field show-text",
    "capture-apply": "vault config source page adapter field plan-hash",
    "observe-inspect": "vault config selection source-root allow-move",
    "observe-apply": "vault config selection source-root allow-move plan-hash",
    "baseline-inspect": "vault config selection",
    "baseline-apply": "vault config selection plan-hash",
    "source-history": "vault config observation-id source-root",
    "source-check": "vault config root-id source-root",
    "source-record": "locator source content-hash",
}
# These are refused by the command-line parser itself, with exit 2. The rest use the command's own error.
PARSER_REFUSALS = set(("prefix expected-snapshot answer-window probe-semantic probe-filesystem batch-size batch-timeout "
                       "adapter field show-text configure apply confirm sync-owner python "
                       "moved-from replace-ownership-record " + _FILTERS).split())
COMMAND_ERRORS = {"read": (1, "invalid-read"), "outline": (1, "invalid-read"), "catalog": (1, "invalid-catalog"),
                  "source-record": (1, "invalid-arguments"), "source-check": (1, "source-check-error")}


class ReachedIO(BaseException):
    """Not an Exception, so no command handler can turn it into an error report."""


class OptionScopeTests(unittest.TestCase):
    """main() runs in-process with every way to config, vault, state and network replaced by a tripwire."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("option_scope_cli", CLI)
        cls.cli = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", [str(CLI.parent), *sys.path]):
            spec.loader.exec_module(cls.cli)

    def run_main(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as patches:
            for name in ("config_path", "load_config", "resolve_vault", "load_source", "setup"):
                patches.enter_context(mock.patch.object(self.cli, name, side_effect=ReachedIO))
            for target in ("builtins.open", "io.open", "os.open", "socket.socket"):
                patches.enter_context(mock.patch(target, side_effect=ReachedIO))
            patches.enter_context(mock.patch.object(sys, "argv", ["obsidian-second-brain", *argv]))
            patches.enter_context(contextlib.redirect_stdout(stdout))
            patches.enter_context(contextlib.redirect_stderr(stderr))
            try:
                status = self.cli.main()
            except SystemExit as exc:
                status = exc.code
            except ReachedIO:
                status = "reached I/O"
        return status, stdout.getvalue(), stderr.getvalue()

    def assert_refused(self, argv, expected_status, expected_code):
        status, stdout, stderr = self.run_main([*argv, "--json"])
        self.assertEqual(status, expected_status, (stdout, stderr))
        payload = json.loads(stdout)
        self.assertEqual((payload["code"], sorted(payload), stderr), (expected_code, ["code", "error"], ""))
        return payload["error"]

    def test_every_option_is_accepted_or_refused_before_io(self):
        for invocation, accepted in ACCEPTED_OPTIONS.items():
            argv = invocation.split()
            command, accepted = argv[0], set(accepted.split())
            self.assertLessEqual(accepted, set(OPTION_SAMPLES))
            for option, sample in OPTION_SAMPLES.items():
                with self.subTest(invocation=invocation, option=option):
                    if option in accepted:
                        repeated = sample[0] in argv  # --page twice, for one, is a different refusal
                        status, stdout, stderr = self.run_main(argv if repeated else [*argv, *sample])
                        if command == "source-record":  # needs two of its options at once, so one alone stops short
                            self.assertNotIn("unsupported", stderr)
                        else:
                            self.assertEqual(status, "reached I/O", (stdout, stderr))
                    elif command != "setup" and option in PARSER_REFUSALS:
                        self.assert_refused([*argv, *sample], 2, "invalid-read" if command in {"read", "outline"} else "invalid-arguments")
                    else:
                        self.assert_refused([*argv, *sample], *COMMAND_ERRORS.get(command, (2, "invalid-arguments")))

    def test_table_covers_every_command_and_option(self):
        status, stdout, _ = self.run_main(["--help"])
        self.assertEqual(status, 0)
        options = set(re.findall(r"^  (?:-h, )?--([a-z-]+)", stdout, re.M)) | {"no-hybrid"}
        self.assertEqual(options - {"help", "json"}, set(OPTION_SAMPLES))
        commands = set(re.search(r"positional arguments:\s+\{([^}]+)\}", stdout)[1].replace("\n", "").replace(" ", "").split(","))
        # connect and index-adopt have their own parsers and are only dispatched as the first argument.
        self.assertEqual(commands - {"connect", "index-adopt"}, {invocation.split()[0] for invocation in ACCEPTED_OPTIONS})

    def test_position_spelling_and_query_terms(self):
        outline = ["outline", "--vault", "/v", "--page", "wiki/a.md"]
        accepted = (
            ["--limit", "10", "--offset=0", *outline], ["--json", "--no-hybrid", "search", "q"],
            ["search", "--lim", "10", "q"], ["search", "--", "--quick"], ["--ollama-model", "m", "build", "--semantic-chunks"],
        )
        for argv in accepted:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(argv)[0], "reached I/O")
        refused = (
            (["--no-hybrid", *outline], (1, "invalid-read")), (["--quick", *outline], (1, "invalid-read")),
            (["--lim=10", "source-record"], (1, "invalid-arguments")), (["--qui", "batch-apply"], (2, "invalid-arguments")),
            (["--limit=10", "setup", "--vault", "/v"], (2, "invalid-arguments")),
            (["--json", "index-adopt"], (2, "invalid-arguments")),
        )
        for argv, expected in refused:
            with self.subTest(argv=argv):
                self.assert_refused(argv, *expected)
        for invocation in ACCEPTED_OPTIONS:
            command = invocation.split()[0]
            if command != "search":
                with self.subTest(invocation=invocation, query="stray"):
                    argv = invocation.split()
                    argv.insert(1, "stray")
                    self.assert_refused(argv, *COMMAND_ERRORS.get(command, (2, "invalid-arguments")))


if __name__ == "__main__":
    unittest.main()
