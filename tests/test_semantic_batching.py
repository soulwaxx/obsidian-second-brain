"""Semantic build batching, deferral reasons, coverage, and the doctor model-load probe (#97 b).

Every endpoint is a fake loopback HTTP server; no Ollama is needed.
"""
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

CHUNKS = load_source("batching_chunks", str(ROOT / "scripts/semantic-chunks.py"))
CLI_PATH = ROOT / "scripts/obsidian-second-brain.py"
CLI = load_source("batching_cli", str(CLI_PATH))
INDEXER = ROOT / "scripts/bm25-index.py"
OLLAMA_ERROR = "llama runner process has terminated: wrong number of tensors; expected 316, got 314"


class Handler(BaseHTTPRequestHandler):
    """Class attributes configure one scenario; the server is rebuilt for each test."""
    requests = []          # input count of every /api/embed request
    sizes = []             # (input count, total characters) of the same requests
    tag_requests = 0
    max_inputs = None      # a request with more inputs than this stalls (like a slow model)
    stall = 2.0
    fail_from_request = None  # 1-based /api/embed request number from which to answer HTTP 500
    error_body = json.dumps({"error": OLLAMA_ERROR})
    bad_count = False

    def do_GET(self):
        type(self).tag_requests += 1
        body = json.dumps({"models": [{"name": "fixture:latest", "digest": "digest-1"}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        cls = type(self)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        inputs = payload["input"]
        cls.requests.append(len(inputs))
        cls.sizes.append((len(inputs), sum(map(len, inputs))))
        try:
            if cls.max_inputs is not None and len(inputs) > cls.max_inputs:
                time.sleep(cls.stall)
            if cls.fail_from_request is not None and len(cls.requests) >= cls.fail_from_request:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(cls.error_body.encode())
                return
            count = len(inputs) - 1 if cls.bad_count else len(inputs)
            body = json.dumps({"embeddings": [[1.0, 0.0]] * count}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the client timed out and left

    def log_message(self, *_):
        pass


def reset_handler():
    Handler.requests = []
    Handler.sizes = []
    Handler.tag_requests = 0
    Handler.max_inputs = None
    Handler.stall = 2.0
    Handler.fail_from_request = None
    Handler.error_body = json.dumps({"error": OLLAMA_ERROR})
    Handler.bad_count = False


class SemanticBatchingTests(unittest.TestCase):
    def setUp(self):
        reset_handler()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), thread.join(), self.server.server_close()))
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def page(self, name, units, marker="alpha"):
        path = self.vault / "wiki" / name
        path.write_text("# Page\n\n" + "\n\n".join(f"Paragraph {i}: {marker} information." for i in range(units)) + "\n",
                        encoding="utf-8")
        return path

    def build(self, **kwargs):
        return CHUNKS.build(self.vault, self.url, "fixture", **kwargs)

    def cache(self):
        return json.loads((self.vault / CHUNKS.DEFAULT_CACHE).read_text())

    # -- batching ---------------------------------------------------------
    def test_page_with_more_than_100_units_embeds_in_bounded_batches_under_a_short_timeout(self):
        self.page("big.md", 120)
        Handler.max_inputs = 20   # the service stalls on a request larger than this
        result = self.build(timeout=1.0)
        self.assertEqual(result["indexed"], 1, result)
        self.assertEqual(result["deferred"], [])
        self.assertEqual(result["deferredReasons"], {})
        self.assertGreater(sum(Handler.requests), 100)
        self.assertLessEqual(max(Handler.requests), CHUNKS.DEFAULT_BATCH_SIZE)
        self.assertEqual(result["embedRequests"], len(Handler.requests))
        self.assertIn("wiki/big.md", self.cache()["pages"])

    def test_batch_size_and_character_cap_bound_every_request(self):
        self.page("big.md", 30)
        self.build(batch_size=5)
        self.assertLessEqual(max(Handler.requests), 5)
        self.assertEqual(sum(Handler.requests), 31)
        Handler.requests.clear()
        (self.vault / ".vault-meta/retrieval/chunks.json").unlink()
        self.build(batch_chars=120)   # one unit is ~30-40 characters
        self.assertLessEqual(max(Handler.requests), 4)
        self.assertGreater(len(Handler.requests), 7)
        for bad in ({"batch_size": 0}, {"batch_chars": 0}, {"batch_timeout": 0}):
            with self.assertRaisesRegex(ValueError, "batch settings"):
                self.build(**bad)

    def test_a_single_unit_larger_than_the_character_cap_is_sent_alone_and_succeeds(self):
        (self.vault / "wiki" / "long.md").write_text("# Long\n\n" + "word " * 100 + "\n\nshort one\n\nshort two\n", encoding="utf-8")
        result = self.build(batch_chars=100)
        self.assertEqual((result["indexed"], result["deferred"], result["deferredReasons"]), (1, [], {}))
        alone = [chars for count, chars in Handler.sizes if count == 1 and chars > 100]
        self.assertEqual(len(alone), 1, Handler.sizes)
        self.assertTrue(all(chars <= 100 or count == 1 for count, chars in Handler.sizes), "only a lone unit may exceed the cap")
        self.assertEqual(sum(Handler.requests), 4)
        self.assertIn("wiki/long.md", self.cache()["pages"])

    def test_batch_timeout_is_separate_from_the_query_timeout(self):
        self.page("slow.md", 3)
        Handler.max_inputs = 0   # every embedding request stalls for 2 s
        started = time.monotonic()
        result = self.build(timeout=30.0, batch_timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.9, "the 30 s query timeout does not govern batches")
        self.assertEqual(result["indexed"], 0)

    # -- deferral reasons -------------------------------------------------
    def test_deferred_pages_name_a_reason_for_timeout_and_http_errors(self):
        secret = "ZZ-sentinel-page-text"
        self.page("slow.md", 3, marker=secret)
        Handler.max_inputs = 0
        result = self.build(batch_timeout=0.3)
        self.assertEqual(result["deferred"], ["wiki/slow.md"])
        self.assertEqual(result["deferredReasons"], {"wiki/slow.md": "timeout: no response within 0.3s (batch 1/1)"})

        reset_handler()
        Handler.fail_from_request = 1
        result = self.build()
        self.assertEqual(result["deferredReasons"], {"wiki/slow.md": f"http-500: {OLLAMA_ERROR} (batch 1/1)"})

        reset_handler()   # a non-JSON error body is never copied into the reason
        Handler.error_body = "<html>not json " + secret + "</html>"
        Handler.fail_from_request = 1
        self.assertEqual(self.build()["deferredReasons"], {"wiki/slow.md": "http-500 (batch 1/1)"})

        reset_handler()
        Handler.bad_count = True
        reasons = self.build()["deferredReasons"]
        self.assertTrue(reasons["wiki/slow.md"].startswith("invalid-response: "), reasons)
        self.assertNotIn(secret, json.dumps(reasons))

    def test_a_failed_batch_defers_the_whole_page_without_mixing(self):
        self.page("a-short.md", 2, marker="beta")
        self.page("b-long.md", 40)
        Handler.fail_from_request = 3   # a-short: request 1; b-long: request 2 succeeds, request 3 fails
        result = self.build(batch_size=16)
        cache = self.cache()
        self.assertEqual(result["deferred"], ["wiki/b-long.md"])
        self.assertIn("(batch 2/3)", result["deferredReasons"]["wiki/b-long.md"])
        self.assertEqual(set(cache["pages"]), {"wiki/a-short.md"})
        reachable = {key for entry in cache["pages"].values() for key in entry["inputHashes"]}
        self.assertEqual(set(cache["inputVectors"]["vectors"]), reachable, "no vector of the deferred page is kept")

    def test_unverified_model_and_source_changes_have_reasons(self):
        self.page("a.md", 2)
        with mock.patch.object(CHUNKS, "model_digest", return_value=None):
            result = self.build()
        self.assertEqual(result["deferredReasons"], {"wiki/a.md": "unverified-model: installed model identity could not be verified"})
        racing = self.page("b.md", 2)

        def edit_during_embedding(inputs, *args):
            racing.write_text(racing.read_text() + "edited meanwhile\n")
            return [[1.0, 0.0] for _ in inputs]
        with mock.patch.object(CHUNKS, "embeddings", side_effect=edit_during_embedding):
            result = self.build()
        self.assertEqual(result["deferredReasons"]["wiki/b.md"], "source-changed")

    def test_cli_build_reports_reasons_and_accepts_batch_flags(self):
        self.page("long.md", 40)
        Handler.fail_from_request = 3
        command = [sys.executable, str(CLI_PATH), "build", "--vault", str(self.vault), "--semantic-chunks",
                   "--ollama-url", self.url, "--ollama-model", "fixture", "--batch-size", "4",
                   "--batch-timeout", "5", "--json", "--config", str(self.vault / "absent.json")]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        semantic = json.loads(result.stdout)["semantic"]
        self.assertEqual(semantic["deferred"], ["wiki/long.md"])
        self.assertEqual(semantic["deferredReasons"], {"wiki/long.md": f"http-500: {OLLAMA_ERROR} (batch 3/11)"})
        self.assertEqual(Handler.requests, [4, 4, 4])
        reset_handler()
        Handler.fail_from_request = 3
        plain = subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault), "--semantic-chunks",
                                "--ollama-url", self.url, "--ollama-model", "fixture", "--batch-size", "4"],
                               capture_output=True, text=True)
        self.assertIn(f"Deferred wiki/long.md: http-500: {OLLAMA_ERROR} (batch 3/11)", plain.stdout)
        for flags in (["--batch-size", "4"], ["--batch-timeout", "5"]):
            refused = subprocess.run([sys.executable, str(CLI_PATH), "build", "--vault", str(self.vault),
                                      "--config", str(self.vault / "absent.json"), *flags], capture_output=True, text=True)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("require build --semantic-chunks", refused.stderr)

    # -- coverage ---------------------------------------------------------
    def partially_stale_vault(self):
        self.page("a.md", 2)
        self.page("b.md", 2, marker="beta")
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.assertEqual(self.build()["indexed"], 2)
        self.page("b.md", 2, marker="gamma")   # stale: cached, but the page changed
        self.page("c.md", 2, marker="delta")   # missing: never indexed
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)

    def test_hybrid_search_and_doctor_report_coverage_of_a_partially_stale_cache(self):
        self.partially_stale_vault()
        expected = {"indexed": 1, "total": 3, "stale": 1, "missing": 1}
        search = subprocess.run([sys.executable, str(CLI_PATH), "search", "alpha information", "--vault", str(self.vault),
                                 "--hybrid", "--json", "--ollama-url", self.url, "--ollama-model", "fixture",
                                 "--config", str(self.vault / "absent.json")], capture_output=True, text=True)
        self.assertEqual(search.returncode, 0, search.stderr)
        response = json.loads(search.stdout)
        self.assertEqual(response["fallback"], "hybrid")
        self.assertNotIn("semanticError", response)
        self.assertEqual(response["semanticCoverage"], expected)
        self.assertIn("Semantic coverage: 1/3 pages (1 stale, 1 not indexed)", subprocess.run(
            [sys.executable, str(CLI_PATH), "search", "alpha information", "--vault", str(self.vault), "--hybrid",
             "--ollama-url", self.url, "--ollama-model", "fixture", "--config", str(self.vault / "absent.json")],
            capture_output=True, text=True).stderr)
        requests_before = len(Handler.requests), Handler.tag_requests

        capability = CLI.doctor(self.vault / "absent.json", None, None, self.vault, okf_upgrade=False)["capabilities"]["semanticRerank"]
        self.assertEqual((capability["state"], capability["reason"]), ("stale", "semantic-cache-stale"))
        self.assertEqual(capability["coverage"], expected)
        self.assertIn("1/3 pages", capability["detail"])
        self.assertEqual((len(Handler.requests), Handler.tag_requests), requests_before, "doctor coverage makes no request")

    def doctor(self):
        return CLI.doctor(self.vault / "absent.json", None, None, self.vault, okf_upgrade=False)["capabilities"]["semanticRerank"]

    def test_doctor_coverage_of_a_current_cache_is_supported_and_a_rewrite_updates_it(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        self.assertEqual((self.doctor()["state"], self.doctor()["coverage"]), ("supported", {"indexed": 1, "total": 1, "stale": 0, "missing": 0}))
        head = (self.vault / CHUNKS.DEFAULT_CACHE).read_text()
        self.assertTrue(head.startswith('{"buildStats":'))
        self.assertLess(head.index('"coverage":'), head.index('"inputVectors":'), "the manifest precedes every vector map")
        self.page("a.md", 2, marker="changed")
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.assertEqual(self.doctor()["coverage"], {"indexed": 0, "total": 1, "stale": 1, "missing": 0})

    def test_doctor_never_parses_a_cache_without_the_coverage_header_and_reports_unknown(self):
        self.check_doctor_legacy_cache()

    def check_doctor_legacy_cache(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        path = self.vault / CHUNKS.DEFAULT_CACHE
        legacy = self.cache()
        legacy.pop("coverage")
        legacy["padding"] = "x" * (9 << 20)   # far beyond the 4 MiB header read
        path.write_text(json.dumps(legacy))
        self.assertGreater(path.stat().st_size, 2 * CHUNKS.COVERAGE_HEAD_BYTES)
        parsed = []
        real_loads = json.loads

        def spy(text, *args, **kwargs):
            parsed.append(len(text))
            return real_loads(text, *args, **kwargs)
        started = time.monotonic()
        with mock.patch.object(json, "loads", side_effect=spy):
            capability = self.doctor()
        elapsed = time.monotonic() - started
        self.assertEqual([size for size in parsed if size > 1 << 20], [], "doctor must not parse the cache")
        self.assertIn("coverage", capability)
        self.assertIsNone(capability["coverage"])
        self.assertEqual((capability["state"], capability["reason"]), ("supported", "service-not-probed"))
        self.assertIn("coverage unknown: the cache predates the coverage header; rebuild with `build --semantic-chunks` to report it",
                      capability["detail"])
        human = subprocess.run([sys.executable, str(CLI_PATH), "doctor", "--vault", str(self.vault),
                                "--config", str(self.vault / "absent.json")], capture_output=True, text=True)
        self.assertIn("Semantic coverage: unknown", human.stdout)
        return elapsed

    def test_doctor_coverage_never_opens_a_cache_key_that_is_not_an_eligible_page(self):
        page = self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        fifo, dotted = self.vault / "wiki" / "pipe.md", self.vault / "outside.fifo"
        os.mkfifo(fifo)
        os.mkfifo(dotted)
        (self.vault / "wiki" / "link.md").symlink_to(page)
        path = self.vault / CHUNKS.DEFAULT_CACHE
        cache = self.cache()
        digest = cache["coverage"]["wiki/a.md"]
        cache["coverage"].update({str(dotted): digest, "wiki/../outside.fifo": digest, "wiki/pipe.md": digest,
                                  "wiki/link.md": digest, "../outside.fifo": digest})
        path.write_text(json.dumps(cache, sort_keys=True, separators=(",", ":")))
        opened = []
        projection = CLI.RETRIEVAL_MODULE._index_module.projection
        real_read = projection.read_source

        def spy(source):
            opened.append(Path(source).relative_to(self.vault).as_posix() if Path(source).is_relative_to(self.vault) else str(source))
            if not Path(source).is_file() or Path(source).is_symlink():
                raise OSError("never open a non-regular file")
            return real_read(source)
        with mock.patch.object(projection, "read_source", side_effect=spy):
            capability = self.doctor()
        self.assertEqual(opened, ["wiki/a.md"])
        self.assertEqual(capability["coverage"], {"indexed": 1, "total": 1, "stale": 0, "missing": 0})

    def test_hybrid_search_reports_null_coverage_with_a_reason_when_the_cache_is_unusable(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        (self.vault / CHUNKS.DEFAULT_CACHE).write_text("{not json")
        search = subprocess.run([sys.executable, str(CLI_PATH), "search", "alpha information", "--vault", str(self.vault),
                                 "--hybrid", "--json", "--ollama-url", self.url, "--ollama-model", "fixture",
                                 "--config", str(self.vault / "absent.json")], capture_output=True, text=True)
        response = json.loads(search.stdout)
        self.assertIn("semanticCoverage", response)
        self.assertIsNone(response["semanticCoverage"])
        self.assertTrue(response["semanticCoverageReason"].startswith("coverage unknown: "), response)
        self.assertIn("semanticError", response)

    def test_pi_bridge_doctor_makes_no_network_request(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        config = self.vault / "properties.json"
        config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        bridge = load_source("batching_pi_bridge", str(ROOT / "scripts/pi_wiki_tools.py"))
        reset_handler()
        connects = []
        real_connect = socket.socket.connect

        def spy(sock, address):
            connects.append(address)
            return real_connect(sock, address)
        with mock.patch.dict(os.environ, {"OBSIDIAN_AGENT_CONFIG": str(config), "OBSIDIAN_VAULT_PATH": ""}), \
                mock.patch.object(socket.socket, "connect", spy):
            result = bridge.run("doctor", {})
        capability = result["payload"]["capabilities"]["semanticRerank"]
        self.assertEqual(capability["coverage"], {"indexed": 1, "total": 1, "stale": 0, "missing": 0})
        self.assertNotIn("probe", capability)
        self.assertEqual((Handler.requests, Handler.tag_requests), ([], 0))
        self.assertEqual(connects, [])

    # -- model-load probe -------------------------------------------------
    def test_doctor_probe_surfaces_the_model_load_error_and_is_off_by_default(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        reset_handler()
        Handler.fail_from_request = 1
        base = [sys.executable, str(CLI_PATH), "doctor", "--json", "--vault", str(self.vault),
                "--config", str(self.vault / "absent.json")]
        plain = subprocess.run(base, capture_output=True, text=True)
        self.assertEqual(json.loads(plain.stdout)["capabilities"]["semanticRerank"]["state"], "supported")
        self.assertNotIn("probe", json.loads(plain.stdout)["capabilities"]["semanticRerank"])
        self.assertEqual((Handler.requests, Handler.tag_requests), ([], 0), "default doctor never touches the network")

        probed = subprocess.run([*base, "--probe-semantic", "--ollama-url", self.url, "--ollama-model", "fixture"],
                                capture_output=True, text=True)
        capability = json.loads(probed.stdout)["capabilities"]["semanticRerank"]
        self.assertEqual(capability["probe"]["loads"], False)
        self.assertEqual(capability["probe"]["code"], "http-500")
        self.assertEqual(capability["probe"]["error"], OLLAMA_ERROR)
        self.assertEqual((capability["state"], capability["reason"]), ("unavailable", "model-load-failed"))
        self.assertEqual(Handler.requests, [1], "one short input")
        human = subprocess.run([sys.executable, str(CLI_PATH), "doctor", "--vault", str(self.vault),
                                "--config", str(self.vault / "absent.json"), "--probe-semantic",
                                "--ollama-url", self.url, "--ollama-model", "fixture"],
                               capture_output=True, text=True)
        self.assertIn(f"does not load (http-500: {OLLAMA_ERROR})", human.stdout)

        reset_handler()
        loads = CHUNKS.probe_model(self.url, "fixture", 2.0)
        self.assertEqual((loads["loads"], loads["dimension"], loads["error"]), (True, 2, None))

    def test_a_successful_probe_replaces_the_not_probed_reason(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        reset_handler()
        command = [sys.executable, str(CLI_PATH), "doctor", "--vault", str(self.vault), "--config", str(self.vault / "absent.json"),
                   "--probe-semantic", "--ollama-url", self.url, "--ollama-model", "fixture"]
        capability = json.loads(subprocess.run([*command, "--json"], capture_output=True, text=True).stdout)["capabilities"]["semanticRerank"]
        self.assertTrue(capability["probe"]["loads"], capability)
        self.assertEqual((capability["state"], capability["reason"]), ("supported", None))
        self.assertIn("answered this probe", capability["detail"])
        self.assertNotIn("not probed", capability["detail"])
        self.assertNotIn("service-not-probed", subprocess.run(command, capture_output=True, text=True).stdout)

    def test_probe_of_a_non_loopback_url_keeps_invalid_endpoint_and_does_not_blame_the_model(self):
        self.page("a.md", 2)
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)], check=True, capture_output=True)
        self.build()
        reset_handler()
        probed = subprocess.run([sys.executable, str(CLI_PATH), "doctor", "--json", "--vault", str(self.vault),
                                 "--config", str(self.vault / "absent.json"), "--probe-semantic",
                                 "--ollama-url", "http://example.com:11434", "--ollama-model", "fixture"],
                                capture_output=True, text=True)
        capability = json.loads(probed.stdout)["capabilities"]["semanticRerank"]
        self.assertEqual((capability["probe"]["loads"], capability["probe"]["code"]), (False, "invalid-endpoint"))
        self.assertEqual((capability["state"], capability["reason"]), ("supported", "service-not-probed"))
        self.assertEqual((Handler.requests, Handler.tag_requests), ([], 0))

    def test_probe_is_loopback_only_bounded_and_timed(self):
        refused = CHUNKS.probe_model("http://example.com:11434", "fixture", 1.0)
        self.assertEqual((refused["loads"], refused["code"]), (False, "invalid-endpoint"))
        self.assertEqual(Handler.requests, [])
        Handler.fail_from_request = 1
        Handler.error_body = json.dumps({"error": "x" * 1000 + "\nsecond line"})
        long = CHUNKS.probe_model(self.url, "fixture", 2.0)
        self.assertLessEqual(len(long["error"]), CHUNKS.MAX_DETAIL_CHARS)
        self.assertNotIn("\n", long["error"])
        reset_handler()
        Handler.max_inputs = 0
        slow = CHUNKS.probe_model(self.url, "fixture", 0.3)
        self.assertEqual((slow["loads"], slow["code"], slow["error"]), (False, "timeout", "no response within 0.3s"))
        refused = CHUNKS.probe_model("http://127.0.0.1:1", "fixture", 1.0)
        self.assertEqual((refused["loads"], refused["code"]), (False, "unavailable"))
        bad = subprocess.run([sys.executable, str(CLI_PATH), "search", "q", "--probe-semantic"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--probe-semantic requires doctor", bad.stderr)


if __name__ == "__main__":
    unittest.main()
