import hashlib
import importlib.util
import json
import os
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source

cli = load_source("pi_wiki_cli_tests", str(SCRIPTS / "obsidian-second-brain.py"))
spec = importlib.util.spec_from_file_location("pi_wiki_tools", SCRIPTS / "pi_wiki_tools.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class PiWikiToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pi wiki ü ")
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault space ü"
        (self.vault / "wiki" / "topic").mkdir(parents=True)
        self.page = self.vault / "wiki" / "topic" / "coffee ü.md"
        self.source = "---\ntype: note\n---\n# Coffee\nEspresso evidence.\n"
        self.page.write_text(self.source, encoding="utf-8")
        self.config = self.root / "properties.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        self.env = {"HOME": str(self.root), "OBSIDIAN_AGENT_CONFIG": str(self.config), "OBSIDIAN_VAULT_PATH": "", "PYTHONDONTWRITEBYTECODE": "1"}
        self.old_env = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        cli.INDEX_MODULE.build(self.vault)

    def tearDown(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def snapshot(self):
        return {str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()}

    def test_config_vault_selection_and_cli_payload_parity_without_cwd_dependency(self):
        other = self.root / "other"
        other.mkdir()
        before = self.snapshot()
        result = bridge.run("search", {"query": "espresso"})
        expected = cli.search(self.vault.resolve(), "espresso", 10)
        self.assertEqual(result, {"operation": "search", "ok": True, "payload": expected})
        self.assertEqual(result["payload"]["results"][0]["path"], "wiki/topic/coffee ü.md")
        env_vault = self.root / "env-vault"
        (env_vault / "wiki").mkdir(parents=True)
        os.environ["OBSIDIAN_VAULT_PATH"] = str(env_vault)
        self.assertEqual(bridge.run("search", {"query": "espresso"})["payload"]["vault"], str(env_vault.resolve()))
        self.assertEqual(bridge.run("search", {"query": "espresso", "vault": str(self.vault)})["payload"]["vault"], str(self.vault.resolve()))
        self.assertEqual(self.snapshot(), before, "native reads preserve bytes and mtimes of vault/config/cache")

    def test_search_intermediate_cap_sheds_lowest_rank_annotations(self):
        items = [{'path': f'wiki/{i}.md', 'readRef': {'page': f'wiki/{i}.md'},
                  'lifecycle': {'status': 'é\\"' * 1800}} for i in range(100)]
        original = json.loads(json.dumps(items))
        payload = {'operation': 'search', 'ok': True, 'payload': {'results': items}}
        output = io.StringIO()
        with patch.object(sys, 'argv', ['pi_wiki_tools.py', 'search', '{"query":"x"}']), \
             patch.object(bridge, 'run', return_value=payload), contextlib.redirect_stdout(output):
            self.assertEqual(bridge.main(), 0)
        self.assertLessEqual(len(output.getvalue().encode()), bridge.MAX_TOOL_STDOUT)
        result = json.loads(output.getvalue())['payload']['results']
        self.assertEqual([x['readRef'] for x in result], [x['readRef'] for x in original])
        included = [i for i, item in enumerate(result) if 'lifecycle' in item]
        self.assertTrue(included and len(included) < len(items))
        self.assertEqual(included, list(range(len(included))))

    def test_search_timeout_limit_and_configured_budget(self):
        bridge.validate("search", {"query": "coffee", "timeout": 20})
        with self.assertRaisesRegex(ValueError, "0.1 and 20"):
            bridge.validate("search", {"query": "coffee", "timeout": 20.01})
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {
            "semantic": {"enabled": True, "queryTimeout": 30}}}), encoding="utf-8")
        with patch.object(bridge.cli, "search", return_value={}) as search:
            bridge.run("search", {"query": "coffee"})
            self.assertEqual(search.call_args.args[6], 20)
            bridge.run("search", {"query": "coffee", "timeout": 1})
            self.assertEqual(search.call_args.args[6], 1)

    def test_read_outline_hash_and_coordinate_parity_and_error_envelopes(self):
        digest = hashlib.sha256(self.page.read_bytes()).hexdigest()
        outline = bridge.run("outline", {"page": "wiki/topic/coffee ü.md"})
        expected_outline = cli.READS_MODULE.outline_page(self.vault.resolve(), "wiki/topic/coffee ü.md")
        self.assertEqual(outline["payload"], expected_outline)
        read = bridge.run("read", {"page": "wiki/topic/coffee ü.md", "expectedHash": digest,
                                    "start": 0, "end": len(self.source), "maxChars": 12})
        self.assertEqual(read["payload"]["sourceHash"], digest)
        self.assertTrue(read["payload"]["continuation"])
        saved_argv = sys.argv
        sys.argv = ["pi_wiki_tools.py", "read", json.dumps({"page": "wiki/topic/coffee ü.md", "expectedHash": "0" * 64, "section": "heading:0"})]
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                bridge.main()
        finally:
            sys.argv = saved_argv
        stale = json.loads(output.getvalue())
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["code"], "source-changed")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            bridge.run("read", {"page": "wiki/topic/coffee ü.md", "expectedHash": digest})
        with self.assertRaisesRegex(ValueError, "exactly one"):
            bridge.run("read", {"page": "wiki/topic/coffee ü.md", "expectedHash": digest,
                                 "section": "heading:0", "start": 0, "end": 2})

    def test_unknown_section_id_returns_actionable_invalid_request_without_evidence(self):
        before = self.snapshot()
        params = {"page": "wiki/topic/coffee ü.md",
                  "expectedHash": hashlib.sha256(self.page.read_bytes()).hexdigest()}
        for section in ("Coffee", "heading:999", "missing"):
            with self.subTest(section=section):
                output = io.StringIO()
                with patch.object(sys, "argv", ["pi_wiki_tools.py", "read", json.dumps({**params, "section": section})]), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(bridge.main(), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["operation"], "read")
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], "invalid-request")
                self.assertIn("wiki_outline", result["message"])
                self.assertIn("heading:<offset>", result["message"])
                self.assertLessEqual(len(result["message"]), 1000)
                self.assertNotIn("payload", result)
                self.assertNotIn("Espresso evidence", output.getvalue())
        self.assertEqual(self.snapshot(), before)

    def test_missing_index_is_honest_navigation_fallback_without_cache_creation(self):
        index = self.vault / ".vault-meta/retrieval/bm25.json"
        index.unlink()
        snapshot_without_index = self.snapshot()
        result = bridge.run("search", {"query": "espresso"})
        self.assertEqual(result["payload"]["fallback"], "navigation")
        self.assertEqual(result["payload"]["freshness"], "unavailable")
        self.assertFalse(index.exists())
        self.assertEqual(self.snapshot(), snapshot_without_index)

    def test_missing_markdown_parser_is_structured_dependency_error(self):
        saved_argv = sys.argv
        sys.argv = ["pi_wiki_tools.py", "outline", json.dumps({"vault": str(self.vault), "page": "wiki/topic/coffee ü.md"})]
        output = io.StringIO()
        try:
            with patch.dict(sys.modules, {"markdown_it": None}), contextlib.redirect_stdout(output):
                self.assertEqual(bridge.main(), 0)
        finally:
            sys.argv = saved_argv
        result = json.loads(output.getvalue())
        self.assertEqual(result["operation"], "outline")
        self.assertEqual(result["code"], "dependency-missing")
        self.assertLessEqual(len(result["message"]), 1000)

    def test_explicit_vault_preserves_path_and_other_selection_semantics(self):
        plain = self.root / "sibling"
        spaced = self.root / "sibling "
        plain.mkdir()
        spaced.mkdir()
        alias = self.root / "selected-alias"
        alias.symlink_to(spaced, target_is_directory=True)
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": f" {plain} "}):
            self.assertEqual(cli.resolve_vault(str(spaced), {"vaultPath": str(plain)}), spaced.resolve())
            self.assertEqual(cli.resolve_vault(str(alias), {"vaultPath": str(plain)}), spaced.resolve())
            self.assertEqual(cli.resolve_vault(None, {"vaultPath": str(spaced)}), plain.resolve())
            self.assertEqual(cli.resolve_vault("", {"vaultPath": str(spaced)}), plain.resolve())
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": "   "}):
            self.assertEqual(cli.resolve_vault(None, {"vaultPath": str(spaced)}), spaced.resolve())
            self.assertIsNone(cli.resolve_vault(None, {"vaultPath": None}))
            with patch.object(Path, "cwd", return_value=self.root):
                self.assertEqual(cli.resolve_vault("sibling ", None), spaced.resolve())
        with self.assertRaisesRegex(ValueError, "absolute"):
            bridge.selected_vault({"vault": "relative "}, None)

    def test_explicit_symlink_parent_resolves_in_filesystem_order(self):
        a, b = self.root / "a", self.root / "b"
        (a / "vault").mkdir(parents=True)
        (b / "vault").mkdir(parents=True)
        (b / "child").mkdir()
        (a / "alias").symlink_to(b / "child", target_is_directory=True)
        literal = str(a / "alias" / ".." / "vault")
        self.assertNotEqual(Path(os.path.abspath(literal)).resolve(), (b / "vault").resolve())
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": literal}):
            self.assertEqual(cli.resolve_vault(literal, None), (b / "vault").resolve())
            self.assertEqual(bridge.selected_vault({"vault": literal}, None), (b / "vault").resolve())
            self.assertEqual(cli.resolve_vault(None, None), (a / "vault").resolve())
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": ""}):
            self.assertEqual(cli.resolve_vault(None, {"vaultPath": literal}), (a / "vault").resolve())
            with patch.object(Path, "cwd", return_value=self.root):
                self.assertEqual(cli.resolve_vault("a/alias/../vault", None), (b / "vault").resolve())

    def test_explicit_read_and_outline_do_not_load_selected_config(self):
        digest = hashlib.sha256(self.page.read_bytes()).hexdigest()
        previous = os.environ.get("OBSIDIAN_AGENT_CONFIG")
        os.environ["OBSIDIAN_AGENT_CONFIG"] = str(self.root / "unreadable config directory")
        Path(os.environ["OBSIDIAN_AGENT_CONFIG"]).mkdir()
        try:
            with patch.object(bridge.cli, "config_path", side_effect=AssertionError("explicit read must bypass config")), \
                    patch.object(bridge.cli, "load_config", side_effect=AssertionError("explicit read must bypass config")):
                result = bridge.run("read", {"vault": str(self.vault), "page": "wiki/topic/coffee ü.md",
                                               "expectedHash": digest, "start": 0, "end": 10})
                self.assertTrue(result["ok"], result)
                outline = bridge.run("outline", {"vault": str(self.vault), "page": "wiki/topic/coffee ü.md"})
                self.assertTrue(outline["ok"], outline)
                catalog = bridge.run("catalog", {"vault": str(self.vault)})
                self.assertTrue(catalog["ok"], catalog)
        finally:
            if previous is None:
                os.environ.pop("OBSIDIAN_AGENT_CONFIG", None)
            else:
                os.environ["OBSIDIAN_AGENT_CONFIG"] = previous

    def test_bridge_load_failure_is_structured_dependency_error(self):
        saved_argv = sys.argv
        saved_error = bridge.CLI_LOAD_ERROR
        sys.argv = ["pi_wiki_tools.py", "doctor", "{}"]
        bridge.CLI_LOAD_ERROR = "simulated missing module"
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                self.assertEqual(bridge.main(), 0)
        finally:
            sys.argv = saved_argv
            bridge.CLI_LOAD_ERROR = saved_error
        result = json.loads(output.getvalue())
        self.assertEqual(result["code"], "dependency-missing")
        self.assertLessEqual(len(result["message"]), 1000)

    def test_malformed_config_is_exposed_by_doctor_and_other_operations_fail_closed(self):
        self.config.write_text("{broken", encoding="utf-8")
        doctor = bridge.run("doctor", {})
        self.assertFalse(doctor["ok"])
        self.assertEqual(doctor["code"], "invalid-config")
        self.assertTrue(doctor["payload"]["config"]["error"])
        search = bridge.run("search", {"query": "espresso"})
        self.assertFalse(search["ok"])
        self.assertEqual(search["code"], "invalid-config")
        explicit = bridge.run("read", {"vault": str(self.vault), "page": "wiki/topic/coffee ü.md",
                                        "expectedHash": hashlib.sha256(self.page.read_bytes()).hexdigest(), "start": 0, "end": 4})
        self.assertTrue(explicit["ok"], explicit)

    def test_no_network_without_hybrid_and_hybrid_errors_keep_bm25(self):
        with patch.object(cli.RETRIEVAL_MODULE, "semantic_candidates", side_effect=AssertionError("network attempted")) as call:
            result = bridge.run("search", {"query": "espresso"})
            self.assertEqual(result["payload"]["fallback"], "bm25")
            call.assert_not_called()
        with patch.object(cli.RETRIEVAL_MODULE, "semantic_candidates", side_effect=RuntimeError("offline fixture")):
            result = bridge.run("search", {"query": "espresso", "hybrid": True})
        self.assertEqual(result["payload"]["fallback"], "bm25")
        self.assertEqual(result["payload"]["semanticError"], "offline fixture")
        self.assertTrue(result["payload"]["results"])

    def test_result_envelope_rejects_unknown_fields_and_unbounded_diagnostics(self):
        self.assertFalse(bridge.valid_envelope("search", {"operation": "search", "ok": True, "rawArgs": ["secret"]}))
        self.assertFalse(bridge.valid_envelope("search", {"operation": "search", "ok": False, "message": "x" * 1001}))
        self.assertFalse(bridge.valid_envelope("search", {"operation": "search", "ok": True, "payload": []}))
        self.assertTrue(bridge.valid_envelope("search", {"operation": "search", "ok": True, "payload": {"results": []}}))

    def test_bridge_rejects_extra_fields_and_unbounded_values(self):
        for operation, params in (("doctor", {"args": ["search"]}),
                                  ("search", {"query": "x", "limit": 101}),
                                  ("outline", {"page": "wiki/a.md", "offset": -1}),
                                  ("read", {"page": "wiki/a.md", "expectedHash": "0" * 64, "start": True, "end": 2})):
            with self.subTest(operation=operation, params=params), self.assertRaises(ValueError):
                bridge.validate(operation, params)

    def test_config_selection_without_vault_and_absolute_vault_requirement(self):
        self.config.write_text(json.dumps({}), encoding="utf-8")
        result = bridge.run("search", {"query": "espresso"})
        self.assertEqual(result["code"], "no-vault")
        with self.assertRaises(ValueError):
            bridge.validate("search", {"query": "espresso", "vault": "relative"})

    def test_batch_parameters_are_validated_and_bounded(self):
        op = {"path": "wiki/a.md", "expectedHash": None, "content": "x"}
        bridge.validate("batch-inspect", {"operations": [op]})
        bridge.validate("batch-apply", {"operations": [op], "planHash": "a" * 64})
        bridge.validate("batch-recover", {"planHash": "a" * 64})
        bridge.validate("batch-recover", {"batchId": "11111111-1111-4111-8111-111111111111"})
        too_big = {**op, "content": "x" * bridge.MAX_BATCH_BYTES}
        for operation, params in (("batch-inspect", {"operations": [op], "vault": str(self.vault)}),
                                  ("batch-inspect", {"operations": []}),
                                  ("batch-inspect", {"operations": [op] * (bridge.MAX_BATCH_OPERATIONS + 1)}),
                                  ("batch-inspect", {"operations": [too_big]}),
                                  ("batch-inspect", {"operations": [{**op, "expectedHash": "ABC"}]}),
                                  ("batch-inspect", {"operations": [{**op, "extra": 1}]}),
                                  ("batch-inspect", {"operations": [{"path": "wiki/a.md", "content": "x"}]}),
                                  ("batch-apply", {"operations": [op]}),
                                  ("batch-apply", {"operations": [op], "planHash": "A" * 64}),
                                  ("batch-recover", {}),
                                  ("batch-recover", {"planHash": "a" * 64, "batchId": "11111111-1111-4111-8111-111111111111"}),
                                  ("batch-recover", {"batchId": "not-a-uuid"})):
            with self.subTest(operation=operation, params=str(params)[:80]), self.assertRaises(ValueError):
                bridge.validate(operation, params)
        exactly = {**op, "content": "x" * (bridge.MAX_BATCH_BYTES - len(json.dumps([{**op, "content": ""}], separators=(",", ":"))))}
        self.assertEqual(len(json.dumps([exactly], separators=(",", ":")).encode()), bridge.MAX_BATCH_BYTES)
        bridge.validate("batch-inspect", {"operations": [exactly]})

    def test_batch_operations_read_stdin_only_and_report_review_state(self):
        saved_argv = sys.argv
        try:
            for argv in (["pi_wiki_tools.py", "batch-inspect", "{}"], ["pi_wiki_tools.py", "batch-apply", "{}"]):
                output = io.StringIO()
                sys.argv = argv
                with contextlib.redirect_stdout(output):
                    bridge.main()
                self.assertEqual(json.loads(output.getvalue())["code"], "invalid-request", "batch parameters are never argv")
            operations = [{"path": "wiki/topic/tea.md", "expectedHash": None, "content": "---\ntype: note\n---\n# Tea\n"}]
            output = io.StringIO()
            sys.argv = ["pi_wiki_tools.py", "batch-inspect"]
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps({"operations": operations}).encode()))), contextlib.redirect_stdout(output):
                bridge.main()
            result = json.loads(output.getvalue())
            self.assertTrue(result["ok"], result)
            expected = cli.load_source("pi_wiki_batch_check", str(SCRIPTS / "wiki_batch.py")).inspect(
                self.vault.resolve(), {"version": 1, "operations": operations}, self.config)
            self.assertEqual(result["payload"]["planHash"], expected["planHash"], "same plan hash as batch inspect")
            output = io.StringIO()
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x" * (bridge.MAX_BATCH_STDIN + 1)))), contextlib.redirect_stdout(output):
                bridge.main()
            self.assertIn("256 KiB", json.loads(output.getvalue())["message"])
        finally:
            sys.argv = saved_argv
        self.assertFalse((self.vault / "wiki/topic/tea.md").exists())

    def test_review_summary_drops_diffs_to_fit_the_result_budget(self):
        review = {"planHash": "a" * 64, "operations": [{"path": f"wiki/p{n}.md", "diff": "+" + "\u0001" * 1500, "diffTruncated": True} for n in range(20)]}
        fitted = bridge.fit_review(review)
        self.assertLessEqual(len(json.dumps(fitted, ensure_ascii=False).encode()), bridge.MAX_REVIEW_BYTES)
        self.assertEqual(fitted["operations"][0]["diff"][:1], "+", "earlier pages keep their excerpt")
        self.assertEqual(fitted["operations"][-1]["diff"], "", "the last pages lose theirs first")

    def test_doctor_reports_unfinished_batches_without_writing(self):
        before = self.snapshot()
        batches = bridge.run("doctor", {})["payload"]["batches"]
        self.assertEqual(batches, {"unfinished": [], "unfinishedCount": 0, "unreadable": 0})
        self.assertEqual(self.snapshot(), before)

    def cli_only_journal(self, phase):
        """A CLI-created source-capture batch whose journal has the given phase."""
        batch = cli.load_source("pi_wiki_batch_authority", str(SCRIPTS / "wiki_batch.py"))
        bundle = {"version": 1, "operations": [{"path": ".raw/agent-captures/ref.txt", "expectedHash": None, "content": "payload\n"}]}
        planned = batch.inspect(self.vault.resolve(), bundle, self.config, "source-capture")
        def interrupt():
            raise OSError("stop after approval")
        with self.assertRaisesRegex(OSError, "stop after approval"):
            batch.apply(self.vault.resolve(), bundle, self.config, planned["planHash"], "source-capture",
                        on_persisted=interrupt)
        batch_id = batch.batch_for_plan(self.vault.resolve(), planned["planHash"], authority="source-capture")
        self.assertEqual(batch._load_journal(self.vault.resolve(), batch_id)["phase"], phase)
        return batch_id, planned["planHash"]

    def test_recover_refuses_non_wiki_page_batches_by_id_and_by_plan_hash(self):
        batch_id, plan_hash = self.cli_only_journal("approved")
        by_id = bridge.run_batch("batch-recover", {"batchId": batch_id})
        self.assertEqual((by_id["ok"], by_id["code"]), (False, "authority-cli-only"))
        by_plan = bridge.run_batch("batch-recover", {"planHash": plan_hash})
        self.assertEqual((by_plan["ok"], by_plan["code"]), (False, "batch-refused"), "the plan-hash path only matches wiki-page journals")
        journal = json.loads((self.vault / ".vault-meta/lifecycle/batches" / f"{batch_id}.json").read_text())
        self.assertEqual(journal["phase"], "approved", "the refused recover did not touch the journal")

    def test_doctor_marks_non_wiki_page_batches_cli_only(self):
        batch_id, _ = self.cli_only_journal("approved")
        before = self.snapshot()
        entry = bridge.run("doctor", {})["payload"]["batches"]["unfinished"][0]
        self.assertEqual((entry["batchId"], entry["authority"], entry["cliOnly"]), (batch_id, "source-capture", True))
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
