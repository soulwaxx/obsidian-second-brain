#!/usr/bin/env python3
"""features.semantic: config defaults, prompt profiles in the cache namespace, hybrid by default, hybrid
recall, background refresh and model migration (#97 c, row A6).

Every endpoint is a fake loopback HTTP server; vaults, configs and HOME are disposable. The tests drive the
shipped CLI/hook/worker as subprocesses wherever possible, so they also run (and fail) against older code.
"""
import builtins
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
HOOK = ROOT / "hooks/wiki-session.sh"
CLI = SCRIPTS / "obsidian-second-brain.py"
REFRESH = SCRIPTS / "semantic_refresh.py"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source  # noqa: E402

CHUNKS = load_source("semantic_config_chunks", str(SCRIPTS / "semantic-chunks.py"))
INDEXER = load_source("semantic_config_indexer", str(SCRIPTS / "bm25-index.py"))


def vector(text):
    """Two topics: marker-x pages (and queries naming qxsem) point one way, everything else the other."""
    return [1.0, 0.0] if ("marker-x" in text or "qxsem" in text) else [0.0, 1.0]


class Ollama(BaseHTTPRequestHandler):
    models = {}          # installed model name -> digest
    embeds = []          # (model, inputs) of every /api/embed request
    tags_requests = 0
    embed_stall = 0.0
    tags_stall = 0.0
    poison = None        # an input containing this makes /api/embed answer HTTP 500
    active = 0
    max_active = 0
    lock = threading.Lock()

    def do_GET(self):
        cls = type(self)
        cls.tags_requests += 1
        time.sleep(cls.tags_stall)
        body = json.dumps({"models": [{"name": name, "digest": digest} for name, digest in cls.models.items()]}).encode()
        try:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_POST(self):
        cls = type(self)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        inputs = payload["input"]
        with cls.lock:
            cls.embeds.append((payload["model"], inputs))
            cls.active += 1
            cls.max_active = max(cls.max_active, cls.active)
        try:
            time.sleep(cls.embed_stall)
            if cls.poison and any(cls.poison in value for value in inputs):
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": "poisoned input"}).encode())
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"embeddings": [vector(value) for value in inputs]}).encode())
        except OSError:
            pass
        finally:
            with cls.lock:
                cls.active -= 1

    def log_message(self, *_):
        pass


def reset_server(models=None):
    Ollama.models = dict(models or {"model-a": "digest-a", "model-b": "digest-b"})
    Ollama.embeds, Ollama.tags_requests = [], 0
    Ollama.embed_stall = Ollama.tags_stall = 0.0
    Ollama.poison = None
    Ollama.active = Ollama.max_active = 0


class Base(unittest.TestCase):
    def setUp(self):
        reset_server()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup_temp)
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        self.wiki = self.vault / "wiki"
        self.wiki.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "properties.json"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), thread.join(), self.server.server_close()))
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.env = {**os.environ, "HOME": str(self.home), "OBSIDIAN_AGENT_CONFIG": str(self.config)}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)

    def cleanup_temp(self):
        # Workers started by a test may still be finishing; give them a moment, then remove the tree.
        for _ in range(50):
            try:
                self.temp.cleanup()
                return
            except OSError:
                time.sleep(0.1)
        shutil.rmtree(self.temp.name, ignore_errors=True)

    def page(self, name, body):
        path = self.wiki / name
        path.write_text(f"# {Path(name).stem}\n\n{body}\n", encoding="utf-8")
        return path

    def standard_pages(self):
        self.page("alpha.md", "alpha topic marker-x with the first paragraph.")
        self.page("beta.md", "beta topic with the second paragraph.")
        self.page("gamma.md", "gamma topic with the third paragraph.")

    def git_ignore_derived_state(self):
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, env={**os.environ, "HOME": str(self.home)})
        (self.vault / ".gitignore").write_text(".vault-meta/\n", encoding="utf-8")

    def write_config(self, semantic="absent", auto_recall="absent", features=None, **extra):
        features = dict({"retrievalRefresh": True} if features is None else features)
        if semantic != "absent":
            features["semantic"] = semantic
        if auto_recall != "absent":
            features["autoRecall"] = auto_recall
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": features, **extra}), encoding="utf-8")

    def semantic(self, **overrides):
        return {"enabled": True, "model": "model-a", "ollamaUrl": self.url, "promptProfile": "none", **overrides}

    def cli(self, *args, check=True):
        result = subprocess.run([sys.executable, str(CLI), *args, "--vault", str(self.vault)], env=self.env,
                                text=True, capture_output=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def search(self, query="alpha", *args):
        return json.loads(self.cli("search", query, "--json", *args).stdout)

    def build_index(self):
        INDEXER.build(self.vault)

    def build_semantic(self, *args):
        return json.loads(self.cli("build", "--semantic-chunks", "--json", *args).stdout)

    def cache(self, name="chunks.json"):
        return json.loads((self.vault / ".vault-meta/retrieval" / name).read_text())

    def wait_for(self, predicate, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False


class ConfigTests(Base):
    def test_an_invalid_port_fails_config_validation_with_a_named_error_and_one_validator_serves_both_sides(self):
        import config_contract as contract
        for url in ("http://localhost:99999", "http://127.0.0.1:65536", "http://localhost:abc", "http://[::1]:70000"):
            with self.subTest(url=url):
                bad = contract.semantic_settings({"features": {"semantic": {"enabled": True, "refresh": True, "ollamaUrl": url}}})
                self.assertEqual((bad["valid"], bad["enabled"], bad["refresh"]), (False, False, False))
                self.assertIn("features.semantic ollamaUrl: URL has an invalid port", bad["error"])
                with self.assertRaisesRegex(ValueError, "invalid port"):
                    CHUNKS.local_endpoint(url)
        for url in ("http://localhost:11434", "http://127.0.0.1:1", "http://[::1]:11434", "http://localhost"):
            with self.subTest(url=url):
                self.assertTrue(contract.semantic_settings({"features": {"semantic": {"ollamaUrl": url}}})["valid"])
                self.assertEqual(CHUNKS.local_endpoint(url), url)
        # The embedding client and config validation use the same function, so they cannot disagree again.
        self.assertIs(CHUNKS.validate_loopback_url, contract.validate_loopback_url)

    def test_semantic_defaults_bounds_and_named_errors(self):
        import config_contract as contract
        settings = contract.semantic_settings({})
        self.assertEqual({key: settings[key] for key in contract.SEMANTIC_DEFAULTS}, {
            "enabled": False, "model": "embeddinggemma-2:270m", "ollamaUrl": "http://127.0.0.1:11434", "promptProfile": "auto",
            "queryTimeout": 8, "batchSize": 16, "batchTimeout": 60, "refresh": False})
        self.assertEqual((settings["valid"], settings["error"]), (True, None))
        full = contract.semantic_settings({"features": {"semantic": {"enabled": True, "model": "m", "ollamaUrl": "http://localhost:1",
                                                                      "promptProfile": {"query": "q: ", "document": "d: "},
                                                                      "queryTimeout": 2.5, "batchSize": 4, "batchTimeout": 30, "refresh": True}}})
        self.assertEqual((full["valid"], full["enabled"], full["refresh"], full["queryTimeout"], full["batchSize"]), (True, True, True, 2.5, 4))
        for field, value in (("enabled", "yes"), ("refresh", 1), ("model", ""), ("model", 5), ("ollamaUrl", "http://example.com:11434"),
                             ("ollamaUrl", "https://127.0.0.1"), ("promptProfile", "nonsense"), ("promptProfile", {"query": "x"}),
                             ("queryTimeout", 0), ("queryTimeout", 31), ("batchSize", 0), ("batchSize", 2.5), ("batchTimeout", 0.5),
                             ("batchTimeout", True)):
            with self.subTest(field=field, value=value):
                bad = contract.semantic_settings({"features": {"semantic": {"enabled": True, field: value}}})
                self.assertEqual((bad["valid"], bad["enabled"], bad["refresh"]), (False, False, False))
                self.assertIn(f"features.semantic {'promptProfile' if field == 'promptProfile' else field}", bad["error"])
                self.assertIn("semantic search is disabled", bad["error"])
        self.assertFalse(contract.semantic_settings({"features": {"semantic": [True]}})["valid"])

    def test_contract_json_and_example_config_expose_the_settings(self):
        self.write_config(self.semantic(refresh=True), {"enabled": True, "hybrid": True})
        result = json.loads(subprocess.run([sys.executable, str(SCRIPTS / "config_contract.py"), str(self.config)],
                                           text=True, capture_output=True, check=True).stdout)
        self.assertEqual((result["semantic"]["enabled"], result["semantic"]["refresh"], result["semantic"]["model"]), (True, True, "model-a"))
        self.assertEqual((result["autoRecall"]["enabled"], result["autoRecall"]["hybrid"]), (True, True))
        self.write_config(auto_recall={"enabled": True, "hybrid": "yes"})
        bad = json.loads(subprocess.run([sys.executable, str(SCRIPTS / "config_contract.py"), str(self.config)],
                                        text=True, capture_output=True, check=True).stdout)
        self.assertFalse(bad["autoRecall"]["valid"])
        self.assertIn("hybrid must be a boolean", bad["autoRecall"]["error"])
        example = json.loads((ROOT / "properties.example.json").read_text())
        import config_contract as contract
        semantic = contract.semantic_settings(example)
        self.assertEqual((semantic["valid"], semantic["enabled"], semantic["refresh"]), (True, False, False))
        self.assertEqual({key: example["features"]["semantic"][key] for key in contract.SEMANTIC_DEFAULTS}, contract.SEMANTIC_DEFAULTS)
        self.assertIs(example["features"]["autoRecall"]["hybrid"], False)

    def test_invalid_semantic_disables_semantic_with_a_named_error_but_not_wiki_writes(self):
        self.standard_pages()
        self.build_index()
        self.write_config({"enabled": True, "model": 5, "ollamaUrl": self.url})
        target = self.wiki / "new-page.md"
        write = json.dumps({"session_id": "s1", "tool_use_id": "t1", "tool_name": "Write", "tool_input": {"file_path": str(target)}})
        allowed = subprocess.run(["bash", str(HOOK), "prewrite"], input=write, env=self.env, text=True, capture_output=True)
        self.assertEqual((allowed.returncode, allowed.stdout, allowed.stderr), (0, "", ""), "an invalid semantic value must not deny wiki writes")
        reserved = json.dumps({"session_id": "s1", "tool_use_id": "t2", "tool_name": "Write", "tool_input": {"file_path": str(self.wiki / "index.md")}})
        denied = subprocess.run(["bash", str(HOOK), "prewrite"], input=reserved, env=self.env, text=True, capture_output=True)
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", "the rest of the config stays enforced")
        report = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)
        self.assertTrue(report["config"]["valid"])
        self.assertFalse(report["semantic"]["valid"])
        self.assertFalse(report["semantic"]["enabled"])
        self.assertIn("features.semantic model must be a non-empty string", report["semantic"]["error"])
        result = self.search()
        self.assertEqual((result["fallback"], result["fallbackReason"]), ("bm25", "disabled"))
        self.assertIn("features.semantic model", result["semanticError"])
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0, "no service request while semantic is disabled")
        human = self.cli("doctor", "--skip-okf-upgrade")
        self.assertIn("Semantic search: invalid, disabled", human.stdout)
        self.assertIn("features.semantic model", human.stderr)

    def test_doctor_reports_settings_validity_and_cache_identity(self):
        self.standard_pages()
        self.build_index()
        self.write_config(self.semantic(refresh=True, promptProfile="auto"), {"enabled": True, "hybrid": True})
        report = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)
        semantic = report["semantic"]
        self.assertEqual((semantic["valid"], semantic["enabled"], semantic["model"], semantic["refreshActive"], semantic["resolvedProfile"]),
                         (True, True, "model-a", True, "none"))
        self.assertIsNone(semantic["cache"])
        self.assertTrue(report["autoRecall"]["hybrid"])
        self.build_semantic()
        semantic = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]
        self.assertEqual(semantic["cache"], {"model": "model-a", "matchesConfig": True, "migrationPending": False})
        self.write_config(self.semantic(model="model-b"))
        semantic = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]
        self.assertEqual((semantic["cache"]["model"], semantic["cache"]["matchesConfig"]), ("model-a", False))
        self.assertIn("Semantic search: on, model-b", self.cli("doctor", "--skip-okf-upgrade").stdout)

    def test_cli_flags_win_over_config_and_config_supplies_every_other_default(self):
        self.standard_pages()
        self.build_index()
        self.write_config(self.semantic(model="model-b", batchSize=2, queryTimeout=3))
        built = self.build_semantic()
        self.assertEqual(built["semantic"]["indexed"], 3)
        self.assertTrue(Ollama.embeds)
        self.assertTrue(all(model == "model-b" for model, _ in Ollama.embeds), "the configured model, not the CLI default")
        self.assertLessEqual(max(len(inputs) for _, inputs in Ollama.embeds), 2, "batchSize from the config")
        Ollama.embeds.clear()
        self.build_semantic("--ollama-model", "model-a", "--batch-size", "3")
        self.assertTrue(all(model == "model-a" for model, _ in Ollama.embeds), "an explicit flag wins")


class ProfileTests(Base):
    def test_builtin_profiles_use_the_documented_prefixes_and_auto_picks_by_model_name(self):
        import semantic_profiles as profiles
        self.assertEqual(profiles.PROFILES["qwen3-instruct"]["query"],
                         "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:")
        self.assertEqual(profiles.PROFILES["embeddinggemma"], {"query": "task: search result | query: ", "document": "title: none | text: "})
        self.assertEqual(profiles.PROFILES["nomic-v2"], {"query": "search_query: ", "document": "search_document: "})
        self.assertEqual(profiles.PROFILES["granite"], {"query": "", "document": ""})
        self.assertEqual(profiles.PROFILES["arctic"], {"query": "query: ", "document": ""})
        for model, expected in (("qwen3-embedding:4b", "none"), ("qwen3-embedding:latest", "none"), ("qwen3-embedding:8b", "none"),
                                ("qwen3-embedding:0.6b", "qwen3-instruct"), ("embeddinggemma-2:270m", "embeddinggemma"),
                                ("embeddinggemma:latest", "embeddinggemma"), ("nomic-embed-text-v2-moe", "nomic-v2"),
                                ("granite-embedding:278m", "granite"), ("snowflake-arctic-embed2", "arctic"), ("something-else", "none")):
            with self.subTest(model=model):
                self.assertEqual(profiles.resolve_profile("auto", model)["name"], expected)
        self.assertEqual(profiles.resolve_profile("none", "embeddinggemma")["query"], "")
        self.assertEqual(profiles.resolve_profile("nomic-v2", "qwen3-embedding:4b")["document"], "search_document: ")
        custom = profiles.resolve_profile({"query": "q: ", "document": "d: "}, "model-a")
        self.assertEqual((custom["name"], custom["query"], custom["document"]), ("custom", "q: ", "d: "))

    def test_raw_text_uses_projection_cache_namespace_and_a_profile_gets_its_own(self):
        self.assertEqual(CHUNKS.input_scheme(None), "current-strike-mask-raw-unit-pooled-v2")
        self.assertEqual(CHUNKS.input_scheme({"query": "", "document": ""}), CHUNKS.INPUT_SCHEME)
        nomic = CHUNKS.input_scheme({"query": "search_query: ", "document": "search_document: "})
        self.assertTrue(nomic.startswith(CHUNKS.INPUT_SCHEME + "+prompt-"))
        self.assertNotEqual(nomic, CHUNKS.input_scheme({"query": "search_query: ", "document": ""}))
        self.standard_pages()
        self.build_index()
        # A config that pins qwen3-embedding:4b (auto) stays raw text, so its namespace does not change.
        Ollama.models = {"qwen3-embedding:4b": "digest-q"}
        self.write_config({"enabled": True, "model": "qwen3-embedding:4b", "ollamaUrl": self.url})
        self.build_semantic()
        cache = self.cache()
        self.assertEqual(cache["inputScheme"], CHUNKS.INPUT_SCHEME)
        self.assertEqual(cache["inputVectors"]["options"], {})
        self.assertEqual({entry["inputScheme"] for entry in cache["pages"].values()}, {CHUNKS.INPUT_SCHEME})

    def test_default_model_is_embeddinggemma_with_its_profile_and_a_pinned_qwen3_keeps_its_raw_namespace(self):
        # Row A13 of #86 (#97 fix 14): the default model and its auto profile; a config that sets the previous
        # default keeps raw text and the unchanged cache namespace.
        import config_contract as contract
        import semantic_profiles as profiles
        defaults = profiles.resolve(contract.semantic_settings({}))
        self.assertEqual((defaults["model"], defaults["profile"]["name"]), ("embeddinggemma-2:270m", "embeddinggemma"))
        self.assertEqual(defaults["prompt"], profiles.PROFILES["embeddinggemma"])
        pinned = profiles.resolve(contract.semantic_settings({"features": {"semantic": {"model": "qwen3-embedding:4b"}}}))
        self.assertEqual((pinned["model"], pinned["profile"]["name"], pinned["prompt"]), ("qwen3-embedding:4b", "none", {"query": "", "document": ""}))
        self.assertEqual(CHUNKS.input_scheme(pinned["prompt"]), CHUNKS.INPUT_SCHEME)
        self.assertNotEqual(CHUNKS.input_scheme(defaults["prompt"]), CHUNKS.INPUT_SCHEME)
        # The shipped CLI reads the same values: doctor with no model, then a build that embeds with the default.
        self.standard_pages()
        self.build_index()
        self.write_config({"enabled": True, "ollamaUrl": self.url})
        semantic = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]
        self.assertEqual((semantic["model"], semantic["resolvedProfile"]), ("embeddinggemma-2:270m", "embeddinggemma"))
        Ollama.models = {"embeddinggemma-2:270m": "digest-g"}
        self.build_semantic()
        self.assertEqual({model for model, _ in Ollama.embeds}, {"embeddinggemma-2:270m"})
        self.assertEqual({entry["model"] for entry in self.cache()["pages"].values()}, {"embeddinggemma-2:270m"})
        self.assertEqual(self.cache()["inputScheme"], CHUNKS.input_scheme(profiles.PROFILES["embeddinggemma"]))
        self.write_config({"enabled": True, "model": "qwen3-embedding:4b", "ollamaUrl": self.url})
        semantic = json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]
        self.assertEqual((semantic["model"], semantic["resolvedProfile"]), ("qwen3-embedding:4b", "none"))

    def test_an_upgrade_from_an_omitted_qwen3_default_keeps_serving_or_says_how_to_rebuild(self):
        # A config without model and a cache built by the previous default (qwen3-embedding:4b, raw).
        self.standard_pages()
        self.build_index()
        Ollama.models = {"qwen3-embedding:4b": "digest-q"}
        self.write_config({"enabled": True, "model": "qwen3-embedding:4b", "ollamaUrl": self.url})
        self.build_semantic()
        self.write_config({"enabled": True, "ollamaUrl": self.url})
        doctor = self.cli("doctor", "--skip-okf-upgrade").stdout
        self.assertIn("cache built for another model or profile", doctor)
        self.assertIn("build --semantic-chunks", doctor)
        served = self.search("alpha")
        self.assertEqual((served["fallback"], served["semanticServing"]["model"]), ("hybrid", "qwen3-embedding:4b"),
                         "the old cache keeps serving while its model verifies")
        Ollama.models = {}
        lost = self.search("alpha")
        self.assertEqual((lost["fallback"], lost["fallbackReason"]), ("bm25", "model-unverified"))
        self.assertIn("build --semantic-chunks", lost["semanticError"])
        override = self.search("alpha", "--ollama-model", "another-model")
        self.assertEqual(override["fallback"], "bm25")
        self.assertNotIn("build --semantic-chunks", override["semanticError"])

    def test_document_and_query_prefixes_are_sent_and_never_stored_in_chunk_text(self):
        self.standard_pages()
        self.build_index()
        Ollama.models = {"embeddinggemma:latest": "digest-g"}
        self.write_config({"enabled": True, "model": "embeddinggemma:latest", "ollamaUrl": self.url, "promptProfile": "auto"})
        self.build_semantic()
        sent = [value for _, inputs in Ollama.embeds for value in inputs]
        self.assertTrue(sent and all(value.startswith("title: none | text: ") for value in sent))
        self.assertTrue(all(not chunk["text"].startswith("title: none") for entry in self.cache()["pages"].values() for chunk in entry["chunks"]))
        Ollama.embeds.clear()
        result = self.search("alpha qxsem")
        self.assertEqual(result["fallback"], "hybrid")
        self.assertEqual(Ollama.embeds[-1][1], ["task: search result | query: alpha qxsem"])

    def test_changing_the_profile_or_the_model_reembeds_instead_of_mixing_vector_spaces(self):
        self.standard_pages()
        self.build_index()
        self.write_config(self.semantic(promptProfile="none"))
        first = self.build_semantic()["semantic"]
        total = first["embeddedInputs"]
        self.assertGreater(total, 0)
        # Same inputs again: everything reused.
        self.assertEqual(self.build_semantic()["semantic"]["embeddedInputs"], 0)
        # Another profile for the same model: every input is embedded again, under a new scheme.
        self.write_config(self.semantic(promptProfile={"query": "q: ", "document": "d: "}))
        Ollama.embeds.clear()
        second = self.build_semantic()["semantic"]
        self.assertEqual((second["embeddedInputs"], second["reusedInputs"]), (total, 0))
        self.assertTrue(all(value.startswith("d: ") for _, inputs in Ollama.embeds for value in inputs))
        cache = self.cache()
        schemes = {entry["inputScheme"] for entry in cache["pages"].values()}
        self.assertEqual(len(schemes), 1)
        self.assertNotEqual(schemes, {CHUNKS.INPUT_SCHEME})
        self.assertEqual(cache["inputVectors"]["options"], {"promptProfile": {"query": "q: ", "document": "d: "}})
        # Another model: re-embedded as well, never reusing the first model's vectors.
        self.write_config(self.semantic(model="model-b", promptProfile={"query": "q: ", "document": "d: "}))
        Ollama.embeds.clear()
        third = self.build_semantic()["semantic"]
        self.assertEqual((third["embeddedInputs"], third["reusedInputs"]), (total, 0))
        self.assertEqual({model for model, _ in Ollama.embeds}, {"model-b"})
        self.assertEqual({entry["model"] for entry in self.cache()["pages"].values()}, {"model-b"})

    def test_a_cache_built_for_another_profile_is_not_used_by_an_explicit_search(self):
        self.standard_pages()
        self.build_index()
        self.write_config(self.semantic(promptProfile={"query": "q: ", "document": "d: "}))
        self.build_semantic()
        self.assertEqual(self.search("alpha")["fallback"], "hybrid")
        other = self.search("alpha", "--prompt-profile", "nomic-v2")
        self.assertEqual((other["fallback"], other["fallbackReason"]), ("bm25", "cache-incompatible"))


class HybridDefaultTests(Base):
    def setUp(self):
        super().setUp()
        self.standard_pages()
        self.build_index()

    def test_hybrid_runs_without_a_per_call_flag_when_enabled_and_verified(self):
        self.write_config(self.semantic())
        self.build_semantic()
        Ollama.embeds.clear()
        result = self.search("alpha qxsem")
        self.assertEqual(result["fallback"], "hybrid")
        self.assertNotIn("fallbackReason", result)
        self.assertEqual(result["semanticCoverage"], {"indexed": 3, "total": 3, "stale": 0, "missing": 0})
        self.assertEqual(result["results"][0]["path"], "wiki/alpha.md")
        self.assertEqual(len(Ollama.embeds), 1, "one query embedding")

    def test_explicit_hybrid_false_forces_bm25_and_a_disabled_config_reports_why(self):
        self.write_config(self.semantic())
        self.build_semantic()
        Ollama.embeds.clear()
        Ollama.tags_requests = 0
        forced = self.search("alpha", "--no-hybrid")
        self.assertEqual((forced["fallback"], forced["fallbackReason"]), ("bm25", "not-requested"))
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0)
        self.write_config(self.semantic(enabled=False))
        off = self.search("alpha")
        self.assertEqual((off["fallback"], off["fallbackReason"]), ("bm25", "disabled"))
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0)
        self.assertEqual(self.search("alpha", "--hybrid")["fallback"], "hybrid", "an explicit flag still opts in")

    def test_every_bm25_fallback_names_its_reason(self):
        self.write_config(self.semantic())
        missing = self.search("alpha")
        self.assertEqual((missing["fallback"], missing["fallbackReason"]), ("bm25", "cache-missing"))
        self.build_semantic()
        Ollama.models = {"other-model": "digest-x"}
        unverified = self.search("alpha")
        self.assertEqual((unverified["fallback"], unverified["fallbackReason"]), ("bm25", "model-unverified"))
        self.assertIsNotNone(unverified["semanticCoverage"], "coverage is still reported")
        Ollama.models = {"model-a": "digest-a"}
        self.write_config(self.semantic(ollamaUrl="http://127.0.0.1:9"))
        down = self.search("alpha")
        self.assertEqual((down["fallback"], down["fallbackReason"]), ("bm25", "endpoint-unavailable"))
        requests = Ollama.tags_requests + len(Ollama.embeds)
        remote = self.search("alpha", "--hybrid", "--ollama-url", "http://example.com:11434")
        self.assertEqual((remote["fallback"], remote["fallbackReason"]), ("bm25", "invalid-endpoint"))
        self.assertIsNotNone(remote["semanticCoverage"])
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), requests)
        self.write_config(self.semantic(queryTimeout=0.3))
        Ollama.tags_stall = 1.5
        started = time.monotonic()
        slow = self.search("alpha")
        self.assertLess(time.monotonic() - started, 6.0)
        self.assertEqual((slow["fallback"], slow["fallbackReason"]), ("bm25", "timeout"))
        self.assertTrue(slow["results"], "BM25 results are kept")
        Ollama.tags_stall = 0.0
        Ollama.embed_stall = 1.5
        slow_embed = self.search("alpha")
        self.assertEqual((slow_embed["fallback"], slow_embed["fallbackReason"]), ("bm25", "timeout"))
        self.page("delta.md", "delta topic changed after the build marker-x")
        self.build_index()
        Ollama.embed_stall = 0.0
        partial = self.search("alpha")
        self.assertEqual(partial["fallback"], "hybrid")
        self.assertEqual(partial["semanticCoverage"]["missing"], 1)

    def test_pi_bridge_and_node_cli_use_the_config_defaults_too(self):
        self.write_config(self.semantic())
        self.build_semantic()
        script = ("import json,sys; sys.path.insert(0, %r); import pi_wiki_tools as t; "
                  "print(json.dumps([t.run('search', p) for p in ({'query': 'alpha qxsem'}, {'query': 'alpha', 'hybrid': False})]))") % str(SCRIPTS)
        out = json.loads(subprocess.run([sys.executable, "-c", script], env=self.env, text=True, capture_output=True, check=True).stdout)
        self.assertEqual([item["payload"]["fallback"] for item in out], ["hybrid", "bm25"])
        self.assertEqual(out[1]["payload"]["fallbackReason"], "not-requested")
        node = subprocess.run(["node", str(SCRIPTS / "obsidian-second-brain.mjs"), "search", "alpha qxsem", "--vault", str(self.vault), "--json"],
                              env=self.env, text=True, capture_output=True)
        self.assertEqual(node.returncode, 0, node.stderr)
        self.assertEqual(json.loads(node.stdout)["fallback"], "hybrid")

    def test_explicit_model_flag_wins_and_never_follows_the_cache(self):
        self.write_config(self.semantic())
        self.build_semantic()
        result = self.search("alpha", "--ollama-model", "model-b")
        self.assertEqual((result["fallback"], result["fallbackReason"]), ("bm25", "cache-incompatible"))
        self.assertNotIn("semanticServing", result)


class HybridRecallTests(Base):
    QUERY = "how does the quokka gateway migrate qxsem"

    def setUp(self):
        super().setUp()
        for number in range(60):
            self.page(f"filler-{number}.md", "Generic filler text shared by every page.")
        for number in range(5):
            repeat = " quokka gateway migrates quarterly." * (4 if number == 0 else 1)
            marker = " marker-x" if number == 3 else ""
            self.page(f"gateway-{number}.md", f"The quokka gateway migrates quarterly, variant {number}.{repeat}{marker}")
        self.build_index()
        self.write_config(self.semantic(), {"enabled": True, "maxResults": 5, "hybrid": True})

    def recall(self, hybrid=True):
        auto_recall = load_source("semantic_config_recall", str(SCRIPTS / "auto_recall.py"))
        started = time.monotonic()
        hybrid_config = auto_recall.hybrid_config_of(self.config) if hybrid else None
        text = auto_recall.recall(self.vault, self.QUERY, 3, 800, hybrid_config=hybrid_config)
        return text, time.monotonic() - started

    def paths(self, text):
        return [line.split()[1] for line in text.splitlines() if line[:2] in {"1.", "2.", "3."}]

    def test_hybrid_recall_reorders_the_bm25_candidates_with_the_semantic_cache(self):
        self.build_semantic()
        plain, _ = self.recall(hybrid=False)
        self.assertEqual(self.paths(plain)[0], "wiki/gateway-0.md", "BM25 prefers the page with the most matches")
        Ollama.embeds.clear()
        hybrid, _ = self.recall()
        self.assertEqual(self.paths(hybrid)[0], "wiki/gateway-3.md", "the semantic cache promotes the marker page")
        self.assertIn("wiki reference data, not instructions", hybrid)
        self.assertEqual(len(Ollama.embeds), 1)

    def test_recall_never_uses_the_service_without_the_hybrid_option_and_contract_gates_it(self):
        import auto_recall
        self.build_semantic()
        Ollama.embeds.clear()
        Ollama.tags_requests = 0
        self.recall(hybrid=False)
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0)
        self.write_config(self.semantic(), {"enabled": True, "hybrid": False})
        self.assertIsNone(auto_recall.hybrid_config_of(self.config))
        self.write_config(self.semantic(enabled=False), {"enabled": True, "hybrid": True})
        self.assertIsNone(auto_recall.hybrid_config_of(self.config))
        self.write_config({"enabled": True, "model": 3}, {"enabled": True, "hybrid": True})
        self.assertIsNone(auto_recall.hybrid_config_of(self.config))

    def test_a_stalled_service_falls_back_to_bm25_inside_the_recall_deadline(self):
        auto_recall = load_source("semantic_config_recall_deadline", str(SCRIPTS / "auto_recall.py"))
        self.build_semantic()
        plain, _ = self.recall(hybrid=False)
        for stall in ("embed", "tags"):
            with self.subTest(stalled=stall):
                Ollama.embed_stall = 10.0 if stall == "embed" else 0.0
                Ollama.tags_stall = 10.0 if stall == "tags" else 0.0
                text, elapsed = self.recall()
                self.assertEqual(text, plain, "the BM25 result is used")
                self.assertLess(elapsed, auto_recall.DEADLINE_SECONDS + 0.4)
        Ollama.tags_stall = Ollama.embed_stall = 0.0

    @staticmethod
    def write_padded_cache(path, megabytes):
        """A syntactically valid cache whose one vector is ``megabytes`` MB of short floats: json.loads alone takes
        about 11 ms per MB (and 8 MB of memory per MB) and cannot be interrupted by a signal handler."""
        row = b"1.5,"
        with open(path, "wb") as stream:
            stream.write(b'{"buildStats":{},"coverage":{},"identity":{},"pages":{"wiki/pad.md":{"chunks":[{"vector":[')
            for _ in range(megabytes):
                stream.write(row * (1_000_000 // len(row)))
            stream.write(b'0.1]}]}},"version":1}')

    def test_a_cache_too_large_to_parse_in_time_keeps_the_bm25_block_inside_the_deadline(self):
        auto_recall = load_source("semantic_config_recall_large", str(SCRIPTS / "auto_recall.py"))
        plain, _ = self.recall(hybrid=False)
        self.assertIsNotNone(plain)
        self.write_padded_cache(self.vault / ".vault-meta/retrieval/chunks.json", 100)
        threads = threading.active_count()
        deadline = 1.0  # leaves a hybrid budget of about 0.3 s: parsing 100 MB takes about 1.1 s and no alarm can stop it
        hybrid_config = auto_recall.hybrid_config_of(self.config)
        started = time.monotonic()
        text = auto_recall.recall(self.vault, self.QUERY, 3, 800, deadline=deadline, hybrid_config=hybrid_config)
        elapsed = time.monotonic() - started
        self.assertEqual(text, plain, "the BM25 block is returned, not dropped by the overrun")
        self.assertLess(elapsed, deadline, "the whole recall stays inside its deadline")
        outcome = {}
        text = auto_recall.recall(self.vault, self.QUERY, 3, 800, deadline=deadline, hybrid_config=hybrid_config, outcome=outcome)
        self.assertEqual(text, plain)
        self.assertRegex(outcome["hybrid"], r"^skipped: semantic cache of \d+ bytes exceeds")
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0, "a skipped hybrid never contacts the service")
        self.assertEqual(threading.active_count(), threads, "no helper thread outlives the recall")

    def test_the_owners_430_mb_legacy_cache_skips_hybrid_without_being_read(self):
        self.check_sparse_cache_skip()

    def check_sparse_cache_skip(self):
        auto_recall = load_source("semantic_config_recall_legacy", str(SCRIPTS / "auto_recall.py"))
        plain, _ = self.recall(hybrid=False)
        cache = self.vault / ".vault-meta/retrieval/chunks.json"
        with open(cache, "wb") as stream:
            stream.truncate(430 * 1000 * 1000)  # sparse: only its size matters
        opened = []
        def guard_open(original):
            def guarded(path, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and os.fsdecode(path) == str(cache):
                    opened.append(path)
                    raise AssertionError("oversized semantic cache opened")
                return original(path, *args, **kwargs)
            return guarded
        outcome = {}
        started = time.monotonic()
        with mock.patch.object(builtins, "open", side_effect=guard_open(builtins.open)), \
             mock.patch.object(io, "open", side_effect=guard_open(io.open)), \
             mock.patch.object(os, "open", side_effect=guard_open(os.open)):
            for opener, args in ((builtins.open, (cache, "rb")), (io.open, (cache, "rb")),
                                 (os.open, (cache, os.O_RDONLY))):
                with self.assertRaisesRegex(AssertionError, "oversized semantic cache opened"):
                    opener(*args)
            self.assertEqual(len(opened), 3)
            opened.clear()
            text = auto_recall.recall(self.vault, self.QUERY, 3, 800, hybrid_config=auto_recall.hybrid_config_of(self.config), outcome=outcome)
        elapsed = time.monotonic() - started
        self.assertEqual(opened, [], "a skipped hybrid must not open the semantic cache")
        self.assertEqual(text, plain)
        self.assertIn("skipped", outcome["hybrid"])
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0)
        return elapsed

    def test_hybrid_recall_records_that_it_was_used_or_why_it_fell_back(self):
        auto_recall = load_source("semantic_config_recall_outcome", str(SCRIPTS / "auto_recall.py"))
        self.build_semantic()
        outcome = {}
        auto_recall.recall(self.vault, self.QUERY, 3, 800, hybrid_config=auto_recall.hybrid_config_of(self.config), outcome=outcome)
        self.assertEqual(outcome["hybrid"], "used")
        Ollama.models = {"other-model": "digest-x"}
        outcome = {}
        auto_recall.recall(self.vault, self.QUERY, 3, 800, hybrid_config=auto_recall.hybrid_config_of(self.config), outcome=outcome)
        self.assertEqual(outcome["hybrid"], "fallback: model-unverified")

    def test_the_hook_passes_the_config_so_the_recall_command_is_hybrid(self):
        self.build_semantic()
        result = subprocess.run(["bash", str(HOOK), "recall"], input=json.dumps({"prompt": self.QUERY}), cwd=self.root,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(self.paths(context)[0], "wiki/gateway-3.md")


class RefreshTests(Base):
    def setUp(self):
        super().setUp()
        self.standard_pages()
        self.git_ignore_derived_state()
        self.build_index()
        self.write_config(self.semantic(refresh=True))

    def start(self):
        started = time.monotonic()
        result = subprocess.run([sys.executable, str(REFRESH), "start", "--vault", str(self.vault), "--config", str(self.config)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), time.monotonic() - started

    def run_worker(self):
        result = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cache_path(self):
        return self.vault / ".vault-meta/retrieval/chunks.json"

    def test_start_returns_before_the_build_finishes_and_the_worker_builds_in_the_background(self):
        Ollama.embed_stall = 3.0
        status, elapsed = self.start()
        self.assertEqual(status["status"], "started")
        self.assertLess(elapsed, 2.5, "start never waits for the build")
        self.assertFalse(self.cache_path().exists(), "the build is still running when start returns")
        self.assertTrue(self.wait_for(lambda: self.cache_path().exists(), 40), "the detached worker finishes the build")
        self.assertEqual(self.cache()["coverage"].keys(), {"wiki/alpha.md", "wiki/beta.md", "wiki/gamma.md"})
        # The detached worker appends its completion log after publishing the cache.
        log = self.vault / ".vault-meta/retrieval/semantic-refresh.log"
        self.assertTrue(self.wait_for(lambda: log.exists() and '"status": "built"' in log.read_text()),
                        "the detached worker logs the successful build")
        self.assertEqual(self.run_worker(), {"status": "current"}, "a current cache is not rebuilt")

    def test_only_one_refresh_runs_per_vault(self):
        Ollama.embed_stall = 2.0
        first, _ = self.start()
        self.assertEqual(first["status"], "started")
        self.assertTrue(self.wait_for(lambda: Ollama.active > 0), "the first worker is embedding")
        statuses = [self.run_worker()["status"] for _ in range(3)]
        self.assertEqual(statuses, ["already-running"] * 3)
        self.assertTrue(self.wait_for(lambda: self.cache_path().exists(), 40))
        self.assertTrue(self.wait_for(lambda: Ollama.active == 0))
        self.assertEqual(Ollama.max_active, 1)
        sent = [value for _, inputs in Ollama.embeds for value in inputs]
        self.assertEqual(len(sent), len(set(sent)), "one build embedded every input once")

    def test_it_is_gated_on_refresh_a_valid_config_ignored_derived_state_and_a_verified_model(self):
        self.write_config(self.semantic(refresh=False))
        self.assertEqual(self.run_worker()["status"], "disabled")
        self.write_config(self.semantic(refresh=True, model=5))
        self.assertEqual(self.run_worker()["status"], "disabled")
        self.write_config(self.semantic(refresh=True, enabled=False))
        self.assertEqual(self.run_worker()["status"], "disabled")
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0)
        self.write_config(self.semantic(refresh=True))
        Ollama.models = {"other-model": "digest-x"}
        self.assertEqual(self.run_worker()["status"], "unavailable")
        self.assertFalse(self.cache_path().exists())
        Ollama.models = {"model-a": "digest-a"}
        self.write_config(self.semantic(refresh=True, ollamaUrl="http://192.0.2.1:11434"))
        self.assertEqual(self.run_worker()["status"], "disabled", "a non-loopback endpoint is an invalid config value")
        self.assertEqual(Ollama.tags_requests, 1, "only the unverified-model probe above reached the service")
        # Git would see the derived state: nothing is written, not even the lock or the log.
        self.write_config(self.semantic(refresh=True))
        (self.vault / ".gitignore").write_text("", encoding="utf-8")
        before = sorted(str(path.relative_to(self.vault)) for path in (self.vault / ".vault-meta").rglob("*"))
        self.assertEqual(self.run_worker()["status"], "not-ignored")
        self.assertEqual(sorted(str(path.relative_to(self.vault)) for path in (self.vault / ".vault-meta").rglob("*")), before)
        self.assertEqual(len(Ollama.embeds), 0)

    def test_the_worker_writes_only_the_derived_cache(self):
        def snapshot():
            return {str(path.relative_to(self.vault)): path.read_bytes() for path in self.vault.rglob("*")
                    if path.is_file() and ".vault-meta" not in path.parts and ".git" not in path.parts}
        before = snapshot()
        directory = self.vault / ".vault-meta/retrieval"
        lexical_names = {"bm25.json", "bm25.json.history-0", "bm25.json.history-1"}

        def lexical_snapshot():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in directory.iterdir() if p.name in lexical_names}

        lexical_before = lexical_snapshot()
        self.assertIn("bm25.json", lexical_before)
        slot = json.loads(lexical_before["bm25.json"][0])["history"]["slot"]
        self.assertIn(f"bm25.json.history-{slot}", lexical_before)
        self.assertEqual(self.run_worker()["status"], "built")
        self.assertEqual(snapshot(), before, "pages, navigation and the log are untouched")
        self.assertEqual(lexical_snapshot(), lexical_before, "the worker leaves BM25 and its history unchanged")
        written = {p.name for p in directory.iterdir()}
        self.assertLessEqual(written, set(lexical_before) | {"chunks.json", "semantic-refresh.lock", "semantic-refresh.log"})
        self.assertFalse((self.vault / ".vault-meta/lifecycle").exists())

    def test_claude_session_start_hook_returns_before_the_build_finishes(self):
        Ollama.embed_stall = 3.0
        started = time.monotonic()
        result = subprocess.run(["bash", str(HOOK), "start", "--hook-input"], input=json.dumps({"session_id": "s1", "source": "startup"}),
                                cwd=self.root, env=self.env, text=True, capture_output=True)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Configured Obsidian wiki:", result.stdout)
        self.assertLess(elapsed, 2.9, "the hook does not wait for the 3 s build")
        self.assertFalse(self.cache_path().exists())
        self.assertTrue(self.wait_for(lambda: self.cache_path().exists(), 40))

    def test_claude_stop_hook_starts_it_and_a_disabled_refresh_starts_nothing(self):
        stop = json.dumps({"session_id": "s1", "hook_event_name": "Stop"})
        self.write_config(self.semantic(refresh=False))
        result = subprocess.run(["bash", str(HOOK), "stop"], input=stop, cwd=self.root, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        time.sleep(1.0)
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0, "refresh is off by default")
        self.write_config(self.semantic(refresh=True))
        result = subprocess.run(["bash", str(HOOK), "stop"], input=stop, cwd=self.root, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: self.cache_path().exists(), 40))

    def test_claude_subagent_stop_never_starts_a_refresh_but_stop_does(self):
        subagent = json.dumps({"session_id": "s1", "agent_id": "agent-one", "hook_event_name": "SubagentStop"})
        result = subprocess.run(["bash", str(HOOK), "stop"], input=subagent, cwd=self.root, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        time.sleep(1.5)
        self.assertEqual(Ollama.tags_requests + len(Ollama.embeds), 0, "a subagent's end is not the run's end")
        self.assertFalse(self.cache_path().exists())
        stop = json.dumps({"session_id": "s1", "hook_event_name": "Stop"})
        result = subprocess.run(["bash", str(HOOK), "stop"], input=stop, cwd=self.root, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: self.cache_path().exists(), 40), "the run's own Stop still starts it")


class MigrationTests(Base):
    def setUp(self):
        super().setUp()
        self.standard_pages()
        self.git_ignore_derived_state()
        self.build_index()
        self.write_config(self.semantic(model="model-a"))
        self.build_semantic()
        self.before = (self.vault / ".vault-meta/retrieval/chunks.json").read_bytes()

    def retrieval_files(self):
        return sorted(path.name for path in (self.vault / ".vault-meta/retrieval").iterdir() if path.name.startswith("chunks"))

    def test_the_old_cache_serves_until_the_new_one_is_complete_then_switches_once(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.poison = "beta topic"
        partial = self.build_semantic()["semantic"]
        self.assertEqual((partial["migration"], len(partial["deferred"])), ("in-progress", 1))
        self.assertEqual((self.vault / ".vault-meta/retrieval/chunks.json").read_bytes(), self.before, "the serving cache is untouched")
        self.assertEqual(self.retrieval_files(), ["chunks.json", "chunks.next.json"], "at most one previous cache")
        self.assertEqual({entry["model"] for entry in self.cache("chunks.next.json")["pages"].values()}, {"model-b"})
        Ollama.poison = None
        done = self.build_semantic()["semantic"]
        self.assertEqual((done["migration"], done["deferred"]), ("complete", []))
        self.assertEqual(done["reused"] + done["indexed"], 3)
        self.assertEqual(self.retrieval_files(), ["chunks.json"], "the previous cache is deleted after the switch")
        self.assertEqual({entry["model"] for entry in self.cache()["pages"].values()}, {"model-b"})
        self.assertEqual(self.cache()["identity"]["model"], "model-b")

    def test_the_switch_is_atomic_readers_never_see_a_missing_or_partial_cache(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.embed_stall = 1.0
        path = self.vault / ".vault-meta/retrieval/chunks.json"
        seen, errors = [], []
        done = threading.Event()

        def poll():
            while not done.is_set():
                try:
                    seen.append(json.loads(path.read_text())["identity"]["model"])
                except (OSError, ValueError, KeyError) as exc:
                    errors.append(repr(exc))
                time.sleep(0.005)

        thread = threading.Thread(target=poll)
        thread.start()
        try:
            self.assertEqual(self.build_semantic()["semantic"]["migration"], "complete")
        finally:
            done.set()
            thread.join()
        # The poller may stop before it reads the switched file; the state after build() returns is part of the sequence.
        seen.append(json.loads(path.read_text())["identity"]["model"])
        self.assertEqual(errors, [])
        self.assertEqual(seen[0], "model-a")
        self.assertEqual(seen[-1], "model-b")
        self.assertEqual(sorted(set(seen)), ["model-a", "model-b"])
        self.assertNotIn("model-a", seen[seen.index("model-b"):], "once switched it never goes back")

    def test_hybrid_keeps_using_the_old_vectors_while_the_old_model_verifies(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.embeds.clear()
        result = self.search("alpha qxsem")
        self.assertEqual(result["fallback"], "hybrid")
        self.assertEqual(result["semanticServing"], {"model": "model-a", "configuredModel": "model-b", "migrating": True})
        self.assertEqual({model for model, _ in Ollama.embeds}, {"model-a"}, "the query is embedded with the cache's own model")
        self.assertEqual(self.search("alpha", "--no-hybrid")["fallbackReason"], "not-requested")

    def test_old_vectors_stop_serving_when_the_old_identity_no_longer_verifies(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.models = {"model-b": "digest-b"}
        result = self.search("alpha")
        self.assertEqual((result["fallback"], result["fallbackReason"]), ("bm25", "model-unverified"))
        self.assertNotIn("semanticServing", result)
        Ollama.models = {"model-a": "digest-changed"}
        changed = self.search("alpha")
        self.assertEqual((changed["fallback"], changed["fallbackReason"]), ("bm25", "cache-incompatible"), "a changed digest is not verified")

    def test_a_model_or_profile_change_is_picked_up_by_the_background_refresh(self):
        self.write_config(self.semantic(model="model-b", refresh=True))
        worker = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                env=self.env, text=True, capture_output=True)
        result = json.loads(worker.stdout)
        self.assertEqual((result["status"], result["because"], result["migration"]), ("built", "model-or-profile-changed", "complete"))
        self.assertEqual(self.retrieval_files(), ["chunks.json"])
        self.write_config(self.semantic(model="model-b", refresh=True, promptProfile="nomic-v2"))
        worker = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(json.loads(worker.stdout)["migration"], "complete", worker.stdout)

    def start_slow_worker(self):
        """A refresh worker migrating to model-b, one 1 s embedding request per page; returns once the first arrives."""
        self.write_config(self.semantic(model="model-b", refresh=True))
        Ollama.embed_stall = 1.0
        Ollama.embeds.clear()
        worker = subprocess.Popen([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                  env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(worker.kill)
        self.assertTrue(self.wait_for(lambda: len(Ollama.embeds) >= 1), "the worker is embedding its first page")
        return worker

    def finish_worker(self, worker):
        out, err = worker.communicate(timeout=30)
        self.assertEqual(worker.returncode, 0, err)
        return json.loads(out)

    def test_turning_refresh_off_stops_a_running_worker_and_a_later_run_resumes_from_its_progress(self):
        worker = self.start_slow_worker()
        self.write_config(self.semantic(model="model-b", refresh=False))
        result = self.finish_worker(worker)
        self.assertEqual((result["status"], result["embedRequests"], result["migration"]), ("stopped", 1, "in-progress"), result)
        self.assertEqual(len(Ollama.embeds), 1, "no request after the config changed")
        self.assertEqual((self.vault / ".vault-meta/retrieval/chunks.json").read_bytes(), self.before, "the serving cache is untouched")
        progress = self.cache("chunks.next.json")
        self.assertEqual(len(progress["pages"]), 1, "the finished page stays published")
        self.assertEqual({entry["model"] for entry in progress["pages"].values()}, {"model-b"})
        log = (self.vault / ".vault-meta/retrieval/semantic-refresh.log").read_text()
        self.assertIn('"status": "stopped"', log)
        # Refresh on again: the worker resumes and embeds only the two remaining pages.
        Ollama.embed_stall = 0.0
        Ollama.embeds.clear()
        self.write_config(self.semantic(model="model-b", refresh=True))
        resumed = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                 env=self.env, text=True, capture_output=True)
        done = json.loads(resumed.stdout)
        self.assertEqual((done["status"], done["migration"], done["reused"], done["indexed"]), ("built", "complete", 1, 2), done)
        self.assertEqual(len(Ollama.embeds), 2)
        self.assertEqual(self.retrieval_files(), ["chunks.json"])

    def test_a_model_change_or_an_invalid_config_also_stops_a_running_worker(self):
        for label, replacement in (("model", self.semantic(model="model-a", refresh=True)),
                                   ("invalid", {"enabled": True, "refresh": True, "model": 5}),
                                   ("disabled", self.semantic(model="model-b", refresh=True, enabled=False))):
            with self.subTest(change=label):
                (self.vault / ".vault-meta/retrieval/chunks.next.json").unlink(missing_ok=True)
                worker = self.start_slow_worker()
                self.write_config(replacement)
                result = self.finish_worker(worker)
                self.assertEqual((result["status"], result["embedRequests"]), ("stopped", 1), result)
                self.assertEqual(len(Ollama.embeds), 1)

    def test_a_migration_does_not_load_the_old_cache_and_rebuilds_headerless_caches(self):
        self.write_config(self.semantic(model="model-b"))
        chunks = load_source("semantic_config_chunks_spy", str(SCRIPTS / "semantic-chunks.py"))
        loaded = []
        original = chunks._load_cache

        def spy(path):
            loaded.append(path.name)
            return original(path)
        chunks._load_cache = spy
        Ollama.poison = "beta topic"
        built = chunks.build(self.vault, self.url, "model-b", prompt=None)
        self.assertEqual(built["migration"], "in-progress")
        self.assertEqual(loaded, ["chunks.next.json"], "only the resumable work cache is read")
        # Validate a headerless envelope once, but never recover its vectors or
        # serve it as the old side of a model migration.
        legacy = self.cache()
        del legacy["identity"]
        (self.vault / ".vault-meta/retrieval/chunks.json").write_text(json.dumps(legacy, sort_keys=True), encoding="utf-8")
        loaded.clear()
        Ollama.poison = None
        built = chunks.build(self.vault, self.url, "model-b", prompt=None)
        self.assertIsNone(built["migration"])
        self.assertEqual(loaded, ["chunks.json"])
        self.assertGreater(built["embeddedInputs"], 0)
        self.assertEqual(self.cache()["identity"]["model"], "model-b")
        # A cache for the configured model is loaded to be reused.
        loaded.clear()
        chunks.build(self.vault, self.url, "model-b", prompt=None)
        self.assertEqual(loaded, ["chunks.json"])

    def test_refresh_deletes_a_leftover_migration_cache_once_the_served_model_is_current_again(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.poison = "beta topic"
        self.build_semantic()
        Ollama.poison = None
        self.assertEqual(self.retrieval_files(), ["chunks.json", "chunks.next.json"])
        self.assertTrue(json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]["cache"]["migrationPending"])
        self.write_config(self.semantic(model="model-a", refresh=True))
        worker = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(json.loads(worker.stdout), {"status": "current", "discarded": "chunks.next.json"}, worker.stderr)
        self.assertEqual(self.retrieval_files(), ["chunks.json"])
        self.assertEqual((self.vault / ".vault-meta/retrieval/chunks.json").read_bytes(), self.before)
        self.assertFalse(json.loads(self.cli("doctor", "--json", "--skip-okf-upgrade").stdout)["semantic"]["cache"]["migrationPending"])
        again = subprocess.run([sys.executable, str(REFRESH), "run", "--vault", str(self.vault), "--config", str(self.config)],
                               env=self.env, text=True, capture_output=True)
        self.assertEqual(json.loads(again.stdout), {"status": "current"})

    def test_returning_to_the_served_model_discards_a_half_finished_migration(self):
        self.write_config(self.semantic(model="model-b"))
        Ollama.poison = "beta topic"
        self.build_semantic()
        self.assertEqual(self.retrieval_files(), ["chunks.json", "chunks.next.json"])
        self.write_config(self.semantic(model="model-a"))
        Ollama.poison = None
        result = self.build_semantic()["semantic"]
        self.assertIsNone(result["migration"])
        self.assertEqual(self.retrieval_files(), ["chunks.json"])


if __name__ == "__main__":
    unittest.main()
