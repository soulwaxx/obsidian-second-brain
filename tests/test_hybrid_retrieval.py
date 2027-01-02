"""Focused hybrid retrieval, freshness, and service-failure contracts."""
import hashlib
import io
import json
import os
import signal
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
RETRIEVE = ROOT / "scripts/retrieval.py"
CLI = ROOT / "scripts/obsidian-second-brain.py"
INDEXER = ROOT / "scripts/bm25-index.py"
CLI_MODULE = load_source("hybrid_fixture_cli", str(CLI))
CHUNKS = load_source("hybrid_fixture_chunks", str(ROOT / "scripts/semantic-chunks.py"))


class DelayedTagsHandler(BaseHTTPRequestHandler):
    started = threading.Event()
    release = threading.Event()
    embed_calls = 0

    def do_GET(self):
        type(self).started.set()
        type(self).release.wait()
        body = json.dumps({"models": [{"name": "fixture", "digest": "digest"}]}).encode()
        try:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # The client correctly timed out and closed this fixture request.

    def do_POST(self):
        type(self).embed_calls += 1
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body = json.dumps({"embeddings": [[0.0, 1.0] for _ in payload["input"]]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class QueryEmbedding(BaseHTTPRequestHandler):
    calls = 0
    tags_calls = []
    post_paths = []
    model_digest = "digest"
    model_name = "fixture"
    requested_models = []
    requested_inputs = []
    failing = False
    tags_failing = False

    def do_GET(self):
        type(self).tags_calls.append(self.path)
        if type(self).tags_failing:
            self.send_response(503)
            self.end_headers()
            return
        body = json.dumps({"models": [{"name": type(self).model_name, "digest": type(self).model_digest}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        type(self).calls += 1
        type(self).post_paths.append(self.path)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requested_models.append(payload["model"])
        type(self).requested_inputs.append(payload["input"])
        if type(self).failing:
            self.send_response(503)
            self.end_headers()
            return
        vectors = [[0.0, 1.0] if "paraphrase" in value.casefold() or "semantic target" in value.casefold() or "uncomplicated cure" in value.casefold() else [1.0, 0.0]
                   for value in payload["input"]]
        body = json.dumps({"embeddings": vectors}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class SemanticExcerptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.retrieval = load_source("semantic_excerpt_policy", str(RETRIEVE))

    def test_projected_unicode_crlf_and_adjacent_correction(self):
        source = ("Outside chunk.\r\n" + "Background material. " * 24
                  + "Earlier context.\r\nCaffè retention is not 12 days.\r\n"
                  + "Correction: it is 30 days.\r\n~~Caffè retention is 90 days.~~\r\n")
        view = self.retrieval.projection.current(source)
        start = source.index("Background")
        excerpt, left, right = self.retrieval.semantic_excerpt("caffè retention", view, start, len(source))
        self.assertIn("Caffè retention is not 12 days.", excerpt)
        self.assertIn("Correction: it is 30 days.", excerpt)
        self.assertNotIn("90 days", excerpt)
        self.assertEqual(excerpt, " ".join(view[left:right].split()))
        self.assertGreater(left, start)
        self.assertIn("\r\n", source[left:right])
        self.assertLessEqual(len(excerpt), 360)

    def test_fallback_for_ties_long_qualifications_and_incomplete_context(self):
        padding = "Background. " * 40
        for tail in ("Target value is 10. Target value is 20.",
                     "Target value is 10. " + "Long qualification " * 30 + "ends.",
                     "unfinished prior context\nTarget value is 10. Next sentence."):
            source = padding + tail
            with self.subTest(tail=tail[:40]):
                excerpt, start, end = self.retrieval.semantic_excerpt("target value", source, 0, len(source))
                expected, visible_end = self.retrieval.projection.render_span(source, 0, len(source))
                self.assertEqual((excerpt, start, end), (expected, 0, visible_end))

    def test_metadata_and_date_fallback(self):
        frontmatter = "---\r\nanswer: twelve days\r\n---\r\n" + "Background. " * 40 + "\nRetention is 30 days."
        expected = self.retrieval.projection.render_span(frontmatter, 0, len(frontmatter))
        self.assertEqual(self.retrieval.semantic_excerpt("retention", frontmatter, 0, len(frontmatter)),
                         (expected[0], 0, expected[1]))
        source = "Background. " * 40 + "\nstatus: reviewed\nretention: twelve days\nowner: team\n"
        excerpt, start, end = self.retrieval.semantic_excerpt("retention twelve", source, 0, len(source))
        self.assertIn("retention: twelve days", excerpt)
        self.assertEqual(excerpt, " ".join(source[start:end].split()))
        expected = self.retrieval.projection.render_span(source, 0, len(source))
        self.assertEqual(self.retrieval.semantic_excerpt("retention 2025-01-01", source, 0, len(source)),
                         (expected[0], 0, expected[1]))


    def test_window_does_not_drop_later_correction(self):
        for correction in ("Correction: it is only 30 days.", "Rettifica: solo 30 giorni."):
            source = ("Padding. " * 60 + "Here is the policy. Archive retention is 90 days. "
                      "This covers all exports. " + correction)
            excerpt, _, _ = self.retrieval.semantic_excerpt("archive retention", source, 0, len(source))
            self.assertTrue("90 days" not in excerpt or correction in excerpt, excerpt)


class HybridRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name)
        wiki = self.vault / "wiki"
        wiki.mkdir()
        (wiki / "lexical.md").write_text("# Lexical\npainless solution text", encoding="utf-8")
        target = wiki / "semantic-target.md"
        self.target_text = "# Semantic Target\nuncomplicated cure explanation\n"
        target.write_text(self.target_text, encoding="utf-8")
        self.build_index()
        QueryEmbedding.calls = 0
        QueryEmbedding.tags_calls = []
        QueryEmbedding.post_paths = []
        QueryEmbedding.model_digest = "digest"
        QueryEmbedding.model_name = "fixture"
        QueryEmbedding.requested_models = []
        QueryEmbedding.requested_inputs = []
        QueryEmbedding.failing = False
        QueryEmbedding.tags_failing = False
        self.server = HTTPServer(("127.0.0.1", 0), QueryEmbedding)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.write_cache()
        QueryEmbedding.calls = 0
        QueryEmbedding.tags_calls = []
        QueryEmbedding.post_paths = []
        QueryEmbedding.requested_models = []
        QueryEmbedding.requested_inputs = []

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def build_index(self):
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault)],
                       check=True, capture_output=True)

    def write_cache(self):
        result = CHUNKS.build(self.vault, self.url, "fixture")
        self.assertEqual(result["indexed"], 2)

    def retrieve(self, *options):
        result = subprocess.run([sys.executable, str(CLI), "search", "paraphrase solution",
                                 "--vault", str(self.vault), "--json", *options], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_cli_answer_window_preserves_rank_and_full_read_reference(self):
        target = self.vault / "wiki/semantic-target.md"
        source = "Background. " * 42 + "Semantic target paraphrase solution is not approved. Use the provisional solution."
        target.write_text(source)
        self.build_index()
        rebuilt = CHUNKS.build(self.vault, self.url, "fixture")
        self.assertEqual(rebuilt["indexed"], 1, "only the changed page should be reindexed")
        args = ("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        before = self.retrieve(*args)["results"]
        after = self.retrieve(*args, "--answer-window")["results"]
        def invariant(items):
            return [{k: v for k, v in item.items() if not k.startswith("excerpt")} for item in items]
        self.assertEqual(invariant(before), invariant(after))
        item = next(result for result in after if result["path"] == "wiki/semantic-target.md")
        self.assertIn("not approved. Use the provisional solution.", item["excerpt"])
        self.assertEqual(item["excerpt"], " ".join(source[item["excerptStart"]:item["excerptEnd"]].split()))
        self.assertGreater(item["excerptStart"], item["readRef"]["start"])
        self.assertLessEqual(item["excerptEnd"], item["readRef"]["end"])
        self.assertEqual(self.retrieve("--no-hybrid")["results"],
                         self.retrieve("--no-hybrid", "--answer-window")["results"])

    def test_hybrid_annotations_use_the_verified_semantic_snapshot(self):
        target = self.vault / "wiki/semantic-target.md"
        target.write_text("---\ntype: note\nstatus: draft\nstale_after: 2000-01-01\n---\n# Semantic Target\nuncomplicated cure explanation\n")
        self.build_index()
        CHUNKS.build(self.vault, self.url, "fixture")
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        item = next(item for item in result["results"] if item["path"] == "wiki/semantic-target.md")
        self.assertEqual(item["match"], "semantic")
        self.assertEqual(item["lifecycle"]["status"], "draft")
        self.assertEqual(item["lifecycle"]["staleAfter"]["state"], "stale")
        self.assertEqual(item["sourceHash"], hashlib.sha256(target.read_bytes()).hexdigest())

    def test_explicit_hybrid_finds_semantic_page_outside_lexical_candidates_and_groups_pages(self):
        lexical = self.retrieve("--limit", "1")
        self.assertEqual(QueryEmbedding.calls, 0, "default lexical search is service-free")
        self.assertEqual(lexical["results"][0]["path"], "wiki/lexical.md")
        hybrid = self.retrieve("--hybrid", "--limit", "10", "--ollama-url", self.url, "--ollama-model", "fixture")
        target = next(item for item in hybrid["results"] if item["path"] == "wiki/semantic-target.md")
        self.assertEqual(target["match"], "semantic")
        self.assertEqual((target["lineStart"], target["lineEnd"], target["charStart"]), (1, 2, 0))
        self.assertEqual(QueryEmbedding.calls, 1)
        repeated = self.retrieve("--hybrid", "--limit", "10", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertEqual(repeated["results"], hybrid["results"], "fused ranking and ties are deterministic")

    def test_incomplete_page_record_does_not_discard_valid_hybrid_evidence(self):
        cache_path = self.vault / CHUNKS.DEFAULT_CACHE
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        del cache["pages"]["wiki/lexical.md"]["inputHashes"]
        CHUNKS.publish_cache(self.vault, cache)
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertEqual(result["fallback"], "hybrid")
        self.assertEqual(result["semanticCoverage"]["indexed"], 1)
        matches = {item["path"]: item["match"] for item in result["results"]}
        self.assertEqual(matches["wiki/semantic-target.md"], "semantic")
        self.assertEqual(matches["wiki/lexical.md"], "bm25")

    def test_stale_chunk_is_excluded_but_rebuilt_page_level_bm25_is_current(self):
        target = self.vault / "wiki/semantic-target.md"
        target.write_text("# Updated\nparaphrase solution now lexical\n", encoding="utf-8")
        self.build_index()
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        target_result = next(item for item in result["results"] if item["path"] == "wiki/semantic-target.md")
        self.assertEqual(target_result["match"], "bm25", "stale vector cannot be evidence")

    def fill_vault(self, count=60):
        """Pages that share one query word, plus one whose title is the query."""
        wiki = self.vault / "wiki"
        for number in range(count):
            (wiki / f"filler-{number:02}.md").write_text(f"# Filler {number}\nsolution notes {number}\n", encoding="utf-8")
        exact = wiki / "exact.md"
        exact.write_text("# Paraphrase solution\nparaphrase solution\n", encoding="utf-8")
        self.build_index()
        built = CHUNKS.build(self.vault, self.url, "fixture")
        self.assertEqual((built["indexed"], built["reused"]), (count + 1, 2))
        return exact

    def hybrid(self, *options):
        result = self.retrieve("--hybrid", "--limit", "100", "--ollama-url", self.url, "--ollama-model", "fixture", *options)
        self.assertEqual(result["fallback"], "hybrid")
        return result

    def test_edited_page_keeps_its_rank_until_its_embeddings_are_rebuilt(self):
        exact = self.fill_vault()
        complete = self.hybrid()
        self.assertEqual(complete["results"][0]["path"], "wiki/exact.md")
        self.assertEqual(complete["semanticCoverage"]["stale"], 0)
        exact.write_text(exact.read_text(encoding="utf-8") + "one more line\n", encoding="utf-8")
        self.build_index()
        edited = self.hybrid()
        self.assertEqual(edited["semanticCoverage"]["stale"], 1)
        first = edited["results"][0]
        self.assertEqual((first["path"], first["match"]), ("wiki/exact.md", "bm25"))
        self.assertNotIn("semanticScore", first)
        rest = lambda found: [(item["path"], item["match"]) for item in found["results"] if item["path"] != "wiki/exact.md"]
        self.assertEqual(rest(edited), rest(complete), "pages with current vectors keep their order")
        self.assertEqual(self.retrieve("--limit", "1")["results"][0]["path"], "wiki/exact.md")
        CHUNKS.build(self.vault, self.url, "fixture")
        self.assertEqual(self.hybrid()["results"][0]["match"], "hybrid")

    def test_new_page_and_partial_coverage_rank_by_their_words(self):
        self.fill_vault()
        new = self.vault / "wiki/new.md"
        new.write_text("# Paraphrase solution paraphrase\nparaphrase solution paraphrase solution\n", encoding="utf-8")
        for number in range(0, 60, 2):
            page = self.vault / f"wiki/filler-{number:02}.md"
            page.write_text(page.read_text(encoding="utf-8") + "edited\n", encoding="utf-8")
        self.build_index()
        found = self.hybrid()
        self.assertEqual((found["semanticCoverage"]["missing"], found["semanticCoverage"]["stale"]), (1, 30))
        self.assertEqual({item["path"] for item in found["results"][:2]}, {"wiki/new.md", "wiki/exact.md"})

    def test_excluded_pages_gain_nothing_from_the_missing_vector_rule(self):
        exact = self.fill_vault()
        text = exact.read_text(encoding="utf-8")
        for value in ("no-search", "withdrawn", "mistyped"):
            # The old index still lists the page; its live declaration decides.
            exact.write_text(f"---\ntype: note\nx-osb-retrieval: {value}\n---\n{text}", encoding="utf-8")
            found = self.hybrid()
            self.assertNotIn("exact", json.dumps(found["results"]))
            self.assertEqual(len(found["results"]), 62)

    def test_complete_cache_order_is_unchanged_past_the_semantic_candidate_cap(self):
        self.fill_vault(130)
        module = CLI_MODULE.RETRIEVAL_MODULE
        fuse, known = module.fuse_ranks, []

        def plain(lexical, semantic, scored=None):
            known.append((len(semantic), len(scored)))
            return fuse(lexical, semantic)

        search = lambda: CLI_MODULE.search(self.vault.resolve(), "paraphrase solution", 100, True, self.url, "fixture")["results"]
        found = search()
        with patch.object(module, "fuse_ranks", plain):
            self.assertEqual(found, search())
        self.assertEqual(known, [(module.MAX_SEMANTIC_CANDIDATES, 133)])

    def test_fusion_treats_only_unscored_pages_as_unknown(self):
        fuse = CLI_MODULE.RETRIEVAL_MODULE.fuse_ranks
        lexical = [("a", 9.0), ("b", 8.0), ("c", 7.0)]
        semantic = [("c", 0.9, 0, {}), ("d", 0.8, 0, {})]
        self.assertEqual(fuse(lexical, semantic, {"a", "b", "c", "d"}), fuse(lexical, semantic),
                         "a page past the semantic candidate cap has a current vector and keeps its score")
        ranked, data = fuse(lexical, semantic, {"b", "c", "d"})
        self.assertEqual(ranked[0], "a")
        self.assertEqual(data["a"], (2 / 61, None))
        self.assertEqual({page: data[page] for page in "bcd"}, {page: fuse(lexical, semantic)[1][page] for page in "bcd"})

    def test_installed_model_digest_change_invalidates_cached_vectors_via_localhost(self):
        QueryEmbedding.model_digest = "new-digest"
        result = self.retrieve("--hybrid", "--ollama-url", self.url.replace("127.0.0.1", "localhost"),
                               "--ollama-model", "fixture")
        self.assertTrue(QueryEmbedding.tags_calls)
        self.assertTrue(all(path == "/api/tags" for path in QueryEmbedding.tags_calls))
        self.assertNotIn("wiki/semantic-target.md", [item["path"] for item in result["results"]],
                         "vectors from a previous installed model digest are not candidates")
        QueryEmbedding.model_digest = "digest"
        valid = self.retrieve("--hybrid", "--ollama-url", self.url.replace("127.0.0.1", "localhost"),
                              "--ollama-model", "fixture")
        self.assertIn("wiki/semantic-target.md", [item["path"] for item in valid["results"]])
        self.assertTrue(QueryEmbedding.post_paths)
        self.assertTrue(all(path == "/api/embed" for path in QueryEmbedding.post_paths))
        self.assertTrue(all(path == "/api/tags" for path in QueryEmbedding.tags_calls))

    def test_tags_outage_with_working_embed_fails_closed_and_restored_digest_invalidates(self):
        cache_path = self.vault / ".vault-meta/retrieval/chunks.json"
        cached_before = cache_path.read_bytes()
        QueryEmbedding.model_digest = "new-digest"
        QueryEmbedding.tags_failing = True
        retrieve_module = load_source(
            "metadata_outage_retrieval", str(RETRIEVE))
        probe = retrieve_module.embeddings(["probe"], retrieve_module.local_endpoint(self.url), "fixture", 1)
        self.assertEqual(probe, [[1.0, 0.0]], "query embedding endpoint remains available")
        QueryEmbedding.calls = 0
        QueryEmbedding.post_paths = []
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertIn("wiki/lexical.md", [item["path"] for item in result["results"]], "page BM25 remains usable during metadata outage")
        self.assertNotIn("wiki/semantic-target.md", [item["path"] for item in result["results"]])
        self.assertEqual(QueryEmbedding.calls, 0,
                         "unverifiable cache identity is rejected before semantic query ranking")
        self.assertEqual(cache_path.read_bytes(), cached_before,
                         "unverified cache is retained unchanged for later verified reuse")

        QueryEmbedding.tags_failing = False
        restored = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertIn("wiki/lexical.md", [item["path"] for item in restored["results"]])
        self.assertNotIn("wiki/semantic-target.md", [item["path"] for item in restored["results"]],
                         "restored v2 metadata invalidates the still-cached v1 vectors")
        self.assertEqual(QueryEmbedding.calls, 0)
        self.assertEqual(cache_path.read_bytes(), cached_before)

    def test_embedding_http_error_response_is_closed_and_exception_is_preserved(self):
        response = io.BytesIO(b"service unavailable")
        error = urllib.error.HTTPError(
            self.url, 503, "Service Unavailable", {}, response)

        class FailingOpener:
            def open(self, *_args, **_kwargs):
                raise error

        retrieve_module = load_source("embedding_http_error_retrieval", str(RETRIEVE))
        with patch("urllib.request.build_opener", return_value=FailingOpener()):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                retrieve_module.embeddings(["query"], self.url, "fixture", 1)
        self.assertIs(raised.exception, error)
        self.assertTrue(response.closed)

    def test_localhost_mixed_resolution_refuses_before_sending_any_data(self):
        retrieve = load_source("mixed_origin_retrieval", str(RETRIEVE))
        endpoint = self.url.replace("127.0.0.1", "localhost")
        port = self.server.server_port
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                   for ip in ("127.0.0.1", "192.0.2.1")]
        with patch("socket.getaddrinfo", return_value=answers), patch("socket.socket.connect") as connect:
            connect.side_effect = OSError("no actual connection allowed")
            why = {}
            self.assertIsNone(CHUNKS.model_digest(endpoint, "fixture", timeout=1, why=why))
            self.assertEqual(why["reason"], "endpoint-unavailable")
            with self.assertRaises((OSError, ValueError)):
                retrieve.embeddings(["query"], endpoint + "/api/embed", "fixture", 1)
            connect.assert_not_called()

    def test_localhost_resolution_consumes_the_connection_budget(self):
        endpoint = self.url.replace("127.0.0.1", "localhost")
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", self.server.server_port))]
        release, finished = threading.Event(), threading.Event()

        def slow_resolve(*_args, **_kwargs):
            try:
                release.wait(10)
                return answers
            finally:
                finished.set()

        with patch("socket.getaddrinfo", side_effect=slow_resolve) as resolve, patch("socket.socket.connect") as connect:
            try:
                why = {}
                self.assertIsNone(CHUNKS.model_digest(endpoint, "fixture", timeout=0.01, why=why))
                # It gave up while the resolver was still blocked; a time limit would depend on the machine's load.
                self.assertFalse(finished.is_set())
                self.assertEqual(why["reason"], "timeout")
                for _ in range(3):
                    self.assertIsNone(CHUNKS.model_digest(endpoint, "fixture", timeout=0.01))
                resolve.assert_called_once()
                connect.assert_not_called()
            finally:
                release.set()
                self.assertTrue(finished.wait(10))

    @unittest.skipUnless(hasattr(signal, "setitimer"), "requires interval timers")
    def test_active_alarm_resolves_without_a_helper(self):
        import loopback_url

        class AlarmExpired(BaseException):
            pass

        def expire(_signum, _frame):
            raise AlarmExpired()

        completed = []

        def slow_resolve(*_args, **_kwargs):
            time.sleep(10)
            completed.append(True)

        previous = signal.signal(signal.SIGALRM, expire)
        try:
            with patch("socket.getaddrinfo", side_effect=slow_resolve), \
                    patch("threading.Thread.start", side_effect=AssertionError("helper started")):
                signal.setitimer(signal.ITIMER_REAL, 0.01)
                with self.assertRaises(AlarmExpired):
                    loopback_url._resolve_localhost("localhost", 80, time.monotonic() + 60)
                self.assertEqual(completed, [])  # the alarm interrupted the lookup itself
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def test_localhost_pins_one_resolution_and_falls_back_to_ipv6(self):
        class IPv6Server(HTTPServer):
            address_family = socket.AF_INET6
        try:
            server = IPv6Server(("::1", 0), QueryEmbedding)
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_port
        self.assertEqual(CHUNKS.model_digest(f"http://[::1]:{port}", "fixture"), "digest")
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
                   (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]
        with patch("socket.getaddrinfo", side_effect=[answers]) as resolve:
            self.assertEqual(CHUNKS.model_digest(f"http://localhost:{port}", "fixture"), "digest")
            resolve.assert_called_once()

    def test_invalid_embedding_origins_are_rejected_before_any_opener_dispatch(self):
        retrieve_module = load_source(
            "retrieval_origin_contract", str(RETRIEVE))
        chunks_module = load_source(
            "chunk_origin_contract", str(ROOT / "scripts/semantic-chunks.py"))
        with patch("urllib.request.build_opener") as build_opener:
            for origin in ("http://local/api/embed", "https://localhost/api/embed",
                           "http://localhost:bad/api/embed"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    retrieve_module.embeddings(["query"], origin, "fixture", 1)
            for origin in ("http://local", "https://localhost", "http://localhost:bad"):
                with self.subTest(origin=origin), self.assertRaises(ValueError):
                    chunks_module._request(origin, "/api/tags", timeout=1)
            build_opener.assert_not_called()

    def test_hybrid_bypasses_proxies_rejects_remote_and_does_not_follow_redirects(self):
        env = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
               "NO_PROXY": "", "no_proxy": ""}
        command = [sys.executable, str(CLI), "search", "paraphrase solution", "--vault", str(self.vault),
                   "--json", "--hybrid", "--ollama-model", "fixture"]
        result = subprocess.run(command + ["--ollama-url", self.url], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)["fallback"], "hybrid")
        self.assertEqual(QueryEmbedding.calls, 1)
        remote = subprocess.run(command + ["--ollama-url", "http://example.com"], env=env, text=True, capture_output=True, check=True)
        response = json.loads(remote.stdout)
        self.assertEqual(response["fallback"], "bm25")
        self.assertIn("wiki/lexical.md", [item["path"] for item in response["results"]])
        self.assertEqual(QueryEmbedding.calls, 1)

        class RedirectTarget(BaseHTTPRequestHandler):
            calls = 0
            def do_POST(self):
                type(self).calls += 1
                self.send_response(200)
                self.end_headers()
            def log_message(self, *_):
                pass

        target = HTTPServer(("127.0.0.1", 0), RedirectTarget)
        target_thread = threading.Thread(target=target.serve_forever, daemon=True)
        target_thread.start()
        class RedirectEmbed(BaseHTTPRequestHandler):
            posts = 0
            def do_GET(self):
                body = json.dumps({"models": [{"name": "fixture", "digest": "digest"}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                type(self).posts += 1
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/api/embed")
                self.end_headers()
            def log_message(self, *_):
                pass
        redirect = HTTPServer(("127.0.0.1", 0), RedirectEmbed)
        redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
        redirect_thread.start()
        try:
            redirected = subprocess.run(command + ["--ollama-url", f"http://127.0.0.1:{redirect.server_port}"],
                                        env=env, text=True, capture_output=True, check=True)
            response = json.loads(redirected.stdout)
            self.assertEqual(response["fallback"], "bm25")
            self.assertIn("wiki/lexical.md", [item["path"] for item in response["results"]])
            self.assertEqual(RedirectEmbed.posts, 1)
            self.assertEqual(RedirectTarget.calls, 0)
        finally:
            redirect.shutdown()
            redirect_thread.join()
            redirect.server_close()
            target.shutdown()
            target_thread.join()
            target.server_close()

    def test_metadata_get_uses_query_timeout_and_falls_back_to_bm25(self):
        DelayedTagsHandler.started = threading.Event()
        DelayedTagsHandler.release = threading.Event()
        DelayedTagsHandler.embed_calls = 0
        server = HTTPServer(("127.0.0.1", 0), DelayedTagsHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        process = None
        try:
            process = subprocess.Popen([sys.executable, str(CLI), "search", "paraphrase solution", "--json",
                                        "--vault", str(self.vault), "--hybrid", "--ollama-url", url,
                                        "--ollama-model", "fixture", "--timeout", "0.05"],
                                       text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertTrue(DelayedTagsHandler.started.wait(timeout=2), "metadata GET reached loopback fixture")
            try:
                stdout, stderr = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                self.fail("metadata GET ignored the supplied short timeout (default timeout would be much longer)")
            self.assertEqual(process.returncode, 0, stderr)
            response = json.loads(stdout)
            self.assertEqual(response["fallback"], "bm25")
            self.assertEqual(response["fallbackReason"], "timeout")
            self.assertIn("wiki/lexical.md", [item["path"] for item in response["results"]])
            self.assertNotIn("wiki/semantic-target.md", [item["path"] for item in response["results"]])
            self.assertEqual(DelayedTagsHandler.embed_calls, 0,
                             "unknown model identity must not proceed to query-vector ranking")
        finally:
            DelayedTagsHandler.release.set()
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            server.shutdown()
            thread.join()
            server.server_close()

    def test_trickling_tags_and_embedding_obey_shared_bridge_deadline(self):
        class Trickling(BaseHTTPRequestHandler):
            mode = "tags"
            posts = 0
            def send_trickle(self, body):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.03)
                except OSError:
                    pass
            def do_GET(self):
                body = json.dumps({"models": [{"name": "fixture", "digest": "digest"}]}).encode()
                if type(self).mode == "tags":
                    self.send_trickle(body)
                else:
                    time.sleep(0.25)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
            def do_POST(self):
                type(self).posts += 1
                self.send_trickle(b'{"embeddings": [[0.0, 1.0]]}')
            def log_message(self, *_):
                pass
        server = HTTPServer(("127.0.0.1", 0), Trickling)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = {**os.environ, "HOME": str(self.vault), "OBSIDIAN_AGENT_CONFIG": str(self.vault / "missing.json"),
               "OBSIDIAN_VAULT_PATH": "", "OSB_PI_TOOL_DEADLINE_MS": "1800"}
        try:
            for mode in ("tags", "embed"):
                with self.subTest(mode=mode):
                    Trickling.mode, Trickling.posts = mode, 0
                    params = {"vault": str(self.vault), "query": "paraphrase solution", "hybrid": True,
                              "ollamaModel": "fixture", "ollamaUrl": f"http://127.0.0.1:{server.server_port}", "timeout": 0.6}
                    start = time.monotonic()
                    result = subprocess.run(["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "--pi-tool", "search", json.dumps(params)],
                                            env=env, text=True, capture_output=True, timeout=3, check=True)
                    response = json.loads(result.stdout)
                    self.assertTrue(response["ok"], response)
                    self.assertEqual(response["payload"]["fallback"], "bm25")
                    self.assertEqual(response["payload"]["fallbackReason"], "timeout")
                    self.assertIn("wiki/lexical.md", [item["path"] for item in response["payload"]["results"]])
                    self.assertEqual(Trickling.posts, 0 if mode == "tags" else 1)
                    self.assertLess(time.monotonic() - start, 1.7)
            Trickling.mode, Trickling.posts = "tags", 0
            start = time.monotonic()
            result = subprocess.run([sys.executable, str(CLI), "search", "paraphrase solution", "--vault", str(self.vault),
                                     "--json", "--hybrid", "--ollama-model", "fixture", "--ollama-url",
                                     f"http://127.0.0.1:{server.server_port}", "--timeout", "0.6"],
                                    env=env, text=True, capture_output=True, timeout=3, check=True)
            response = json.loads(result.stdout)
            self.assertEqual(response["fallback"], "bm25")
            self.assertEqual(response["fallbackReason"], "timeout")
            self.assertIn("wiki/lexical.md", [item["path"] for item in response["results"]])
            self.assertEqual(Trickling.posts, 0)
            self.assertLess(time.monotonic() - start, 1.7)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_existing_alarm_is_not_replaced_by_cli_deadline(self):
        import signal
        cli = load_source("deadline_alarm_test", str(CLI))
        previous = signal.getsignal(signal.SIGALRM)
        signal.signal(signal.SIGALRM, lambda *_: None)
        signal.setitimer(signal.ITIMER_REAL, 5)
        try:
            result = cli.search(self.vault.resolve(), "paraphrase solution", 10, True, self.url, "fixture", 0.2, deadline_alarm=True)
            self.assertEqual(result["fallback"], "bm25")
            self.assertIn("existing alarm", result["semanticError"])
            self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 4)
            self.assertEqual(QueryEmbedding.tags_calls, [])
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def test_identity_and_hung_embedding_share_one_budget_before_launcher_kill(self):
        class SlowIdentityHungEmbedding(BaseHTTPRequestHandler):
            posts = 0
            release = threading.Event()
            def do_GET(self):
                time.sleep(0.55)
                body = json.dumps({"models": [{"name": "fixture", "digest": "digest"}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            def do_POST(self):
                type(self).posts += 1
                type(self).release.wait(5)
            def log_message(self, *_):
                pass
        server = HTTPServer(("127.0.0.1", 0), SlowIdentityHungEmbedding)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = self.vault / "isolated-config.json"
        config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.vault), "OBSIDIAN_AGENT_CONFIG": str(config),
               "OBSIDIAN_VAULT_PATH": "", "OSB_PI_TOOL_DEADLINE_MS": "1800"}
        params = {"query": "paraphrase solution", "hybrid": True, "ollamaModel": "fixture",
                  "ollamaUrl": f"http://127.0.0.1:{server.server_port}", "timeout": 1.0}
        try:
            started = time.monotonic()
            result = subprocess.run(["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "--pi-tool", "search", json.dumps(params)],
                                    env=env, text=True, capture_output=True, timeout=4, check=True)
            elapsed = time.monotonic() - started
            response = json.loads(result.stdout)
            self.assertTrue(response["ok"], response)
            self.assertEqual(response["payload"]["fallback"], "bm25")
            self.assertEqual(response["payload"]["fallbackReason"], "timeout")
            self.assertIn("wiki/lexical.md", [item["path"] for item in response["payload"]["results"]])
            self.assertEqual(SlowIdentityHungEmbedding.posts, 1)
            self.assertLess(elapsed, 1.7)
        finally:
            SlowIdentityHungEmbedding.release.set()
            server.shutdown()
            thread.join()
            server.server_close()

    def test_configured_thirty_second_timeout_falls_back_before_native_launcher_deadline(self):
        DelayedTagsHandler.started = threading.Event()
        DelayedTagsHandler.release = threading.Event()
        server = HTTPServer(("127.0.0.1", 0), DelayedTagsHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = self.vault / "isolated-config.json"
        config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"semantic": {
            "enabled": True, "model": "fixture", "ollamaUrl": f"http://127.0.0.1:{server.server_port}",
            "queryTimeout": 30}}}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.vault), "OBSIDIAN_AGENT_CONFIG": str(config),
               "OBSIDIAN_VAULT_PATH": "", "OSB_PI_TOOL_DEADLINE_MS": "30000"}
        try:
            started = time.monotonic()
            result = subprocess.run(["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "--pi-tool", "search",
                                     json.dumps({"query": "paraphrase solution"})], env=env,
                                    text=True, capture_output=True, timeout=28, check=True)
            response = json.loads(result.stdout)
            self.assertTrue(response["ok"], response)
            self.assertEqual(response["payload"]["fallback"], "bm25")
            self.assertEqual(response["payload"]["fallbackReason"], "timeout")
            self.assertIn("wiki/lexical.md", [item["path"] for item in response["payload"]["results"]])
            self.assertLess(time.monotonic() - started, 28)
        finally:
            DelayedTagsHandler.release.set()
            server.shutdown()
            thread.join()
            server.server_close()

    def test_embedding_outage_falls_back_without_hiding_current_bm25(self):
        target = self.vault / "wiki/semantic-target.md"
        target.write_text("# Updated\nparaphrase solution current BM25 text\n", encoding="utf-8")
        self.build_index()
        QueryEmbedding.failing = True
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertEqual(result["fallback"], "bm25")
        self.assertIn("semanticError", result)
        self.assertIn("wiki/semantic-target.md", [item["path"] for item in result["results"]])

    def test_date_search_remains_lexical_and_never_contacts_service(self):
        (self.vault / "wiki/meeting-2026-05-12.md").write_text(
            "# Meeting 2026-05-12\nparaphrase solution", encoding="utf-8")
        self.build_index()
        result = subprocess.run([sys.executable, str(CLI), "search", "meeting 2026-05-12", "--json", "--vault", str(self.vault),
                                 "--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture"],
                                text=True, capture_output=True, check=True)
        response = json.loads(result.stdout)
        self.assertEqual(response["results"][0]["path"], "wiki/meeting-2026-05-12.md")
        self.assertEqual(response["results"][0]["match"], "exact-date")
        self.assertEqual(response["fallbackReason"], "date-query")
        self.assertEqual(QueryEmbedding.calls, 0)
        self.assertEqual(QueryEmbedding.tags_calls, [])

    def test_embedding_defaults_use_embeddinggemma_for_all_build_and_search_entrypoints(self):
        model = "embeddinggemma-2:270m"
        QueryEmbedding.model_name = model
        config = str(self.vault / "absent-fixture-config.json")
        for builder in (CLI, INDEXER):
            command = [sys.executable, str(builder), "build", "--vault", str(self.vault),
                       "--semantic-chunks", "--ollama-url", self.url]
            command += ["--config", config]
            if builder == CLI:
                command += ["--json"]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            cache = json.loads((self.vault / ".vault-meta/retrieval/chunks.json").read_text())
            self.assertEqual(len(cache["pages"]), 2)
            self.assertTrue(all(entry["model"] == model for entry in cache["pages"].values()))
        cache_path = self.vault / ".vault-meta/retrieval/chunks.json"
        before = cache_path.read_bytes()
        for command in (
            [sys.executable, str(CLI), "search", "paraphrase solution", "--config", config, "--json"],
            ["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "search", "paraphrase solution",
             "--config", config, "--json"],
        ):
            result = subprocess.run(command + ["--vault", str(self.vault), "--hybrid", "--ollama-url", self.url],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["fallback"], "hybrid")
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            module = load_source("default_model_cli", str(CLI))
            response = module.search(self.vault.resolve(), "paraphrase solution", 10,
                                     hybrid=True, ollama_url=self.url)
        self.assertEqual(response["fallback"], "hybrid")
        self.assertEqual(set(QueryEmbedding.requested_models), {model})
        self.assertEqual(cache_path.read_bytes(), before, "queries do not rebuild or migrate caches")
        self.assertTrue(all(path == "/api/embed" for path in QueryEmbedding.post_paths), "no model pull")

    def test_hybrid_accepts_profile_override(self):
        model = "embeddinggemma-2:270m"
        QueryEmbedding.model_name = model
        args = ("--hybrid", "--ollama-url", self.url, "--ollama-model", model)
        CHUNKS.build(self.vault, self.url, model)
        raw = self.retrieve(*args, "--prompt-profile", "none")
        self.assertEqual(raw["fallback"], "hybrid")
        self.assertEqual(QueryEmbedding.requested_inputs[-1], ["paraphrase solution"])

        config = str(self.vault / "absent-fixture-config.json")
        subprocess.run([sys.executable, str(INDEXER), "build", "--vault", str(self.vault),
                        "--semantic-chunks", "--ollama-url", self.url, "--config", config],
                       check=True, capture_output=True)
        auto = self.retrieve(*args, "--prompt-profile", "auto")
        self.assertEqual(auto["fallback"], "hybrid")
        self.assertEqual(QueryEmbedding.requested_inputs[-1], ["task: search result | query: paraphrase solution"])

    def test_default_model_preserves_old_model_cache_and_explicit_nomic_override(self):
        old_model = "nomic-embed-text"
        QueryEmbedding.model_name = old_model + ":latest"
        cache_path = self.vault / ".vault-meta/retrieval/chunks.json"
        CHUNKS.build(self.vault, self.url, old_model)
        QueryEmbedding.calls = 0
        QueryEmbedding.post_paths = []
        QueryEmbedding.requested_models = []
        before = cache_path.read_bytes()
        config = str(self.vault / "absent-fixture-config.json")
        command = ["node", str(ROOT / "scripts/obsidian-second-brain.mjs"), "search", "paraphrase solution",
                   "--vault", str(self.vault), "--hybrid", "--ollama-url", self.url, "--config", config, "--json"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["fallback"], "bm25")
        self.assertEqual(QueryEmbedding.calls, 0, "missing default-model identity cannot embed or use Nomic vectors")
        self.assertEqual(cache_path.read_bytes(), before)
        override = subprocess.run(command + ["--ollama-model", old_model], capture_output=True, text=True)
        self.assertEqual(override.returncode, 0, override.stderr)
        self.assertEqual(json.loads(override.stdout)["fallback"], "hybrid")
        self.assertEqual(QueryEmbedding.requested_models, [old_model])
        self.assertEqual(cache_path.read_bytes(), before)
        self.assertTrue(all(path == "/api/embed" for path in QueryEmbedding.post_paths), "no model pull")

    def test_shared_cli_build_opt_in_builds_semantic_cache(self):
        (self.vault / ".vault-meta/retrieval/chunks.json").unlink()
        ordinary = subprocess.run([sys.executable, str(CLI), "build", "--vault", str(self.vault), "--json"],
                                  text=True, capture_output=True)
        self.assertEqual(ordinary.returncode, 0, ordinary.stderr)
        self.assertFalse((self.vault / ".vault-meta/retrieval/chunks.json").exists())
        self.assertEqual(QueryEmbedding.calls, 0, "ordinary CLI build must not contact embeddings")
        result = subprocess.run([sys.executable, str(CLI), "build", "--vault", str(self.vault),
                                 "--semantic-chunks", "--ollama-url", self.url, "--ollama-model", "fixture", "--json"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["indexed"], 2)
        self.assertEqual(response["semantic"]["indexed"], 2)
        self.assertTrue((self.vault / ".vault-meta/retrieval/chunks.json").is_file())

    def test_shared_cli_reports_reused_and_deferred_counts_without_negative_values(self):
        # Explicitly populate unit vectors: legacy pooled caches cannot supply them.
        module = load_source("hybrid_incremental_chunks", str(ROOT / "scripts/semantic-chunks.py"))
        module.build(self.vault, self.url, "fixture")
        target = self.vault / "wiki/semantic-target.md"
        target.write_text("# Updated Target\nnew changed content", encoding="utf-8")
        QueryEmbedding.failing = True
        result = subprocess.run([sys.executable, str(CLI), "build", "--vault", str(self.vault),
                                 "--semantic-chunks", "--ollama-url", self.url,
                                 "--ollama-model", "fixture", "--json"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        semantic = json.loads(result.stdout)["semantic"]
        self.assertEqual(semantic["indexed"], 0)
        self.assertEqual(semantic["reused"], 1)
        self.assertEqual(semantic["deferred"], ["wiki/semantic-target.md"])
        self.assertGreaterEqual(semantic["indexed"], 0)
        self.assertGreaterEqual(semantic["reused"], 0)

    def test_shared_cli_hybrid_search_is_explicit_and_returns_chunk_locations(self):
        result = subprocess.run([sys.executable, str(CLI), "search", "paraphrase solution",
                                 "--vault", str(self.vault), "--hybrid", "--json",
                                 "--ollama-url", self.url, "--ollama-model", "fixture"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        target = next(item for item in response["results"] if item["path"] == "wiki/semantic-target.md")
        self.assertEqual(response["fallback"], "hybrid")
        self.assertEqual(target["match"], "semantic")
        self.assertEqual({key: value for key, value in target.items() if key not in {"sourceHash", "readRef"}},
                         {"path": "wiki/semantic-target.md", "score": target["score"], "match": "semantic",
                          "lineStart": 1, "lineEnd": 2, "charStart": 0, "charEnd": len(self.target_text),
                          "semanticScore": 1.0, "excerpt": "# Semantic Target uncomplicated cure explanation"})
        self.assertAlmostEqual(target["score"], 1 / 61)
        self.assertEqual(target["lineStart"], 1)
        self.assertGreater(target["charEnd"], target["charStart"])
        self.assertEqual(target["readRef"]["start"], target["charStart"])
        self.assertEqual(target["readRef"]["end"], target["charEnd"])
        self.assertEqual(target["readRef"]["view"], "current")
        page = self.vault / target["path"]
        self.assertEqual(target["sourceHash"], target["readRef"]["expectedHash"])
        from retrieval_reads import read_page
        from retrieval_projection import current
        focused = read_page(self.vault, target["path"], target["sourceHash"],
                            start=target["charStart"], end=target["charEnd"], view="current")
        source = page.read_bytes().decode("utf-8", errors="replace")
        self.assertEqual(focused["text"], current(source)[target["charStart"]:target["charEnd"]])
        self.assertIn("uncomplicated cure explanation", focused["text"])
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            module = load_source("hybrid_ref_drift_cli", str(CLI))
        drift_bytes = b"concurrently changed"
        with patch.object(module.READS_MODULE, "read_snapshot",
                          return_value=(drift_bytes, hashlib.sha256(drift_bytes).hexdigest())):
            drift_response = module.search(self.vault.resolve(), "paraphrase solution", 10,
                                           hybrid=True, ollama_url=self.url, ollama_model="fixture")
        drift_target = next(item for item in drift_response["results"] if item["path"] == target["path"])
        self.assertNotIn("sourceHash", drift_target)
        self.assertNotIn("readRef", drift_target)
        legacy = {key: value for key, value in target.items() if key not in {"sourceHash", "readRef"}}
        self.assertEqual({key: value for key, value in drift_target.items() if key not in {"sourceHash", "readRef"}}, legacy)


    def test_forged_unsafe_cache_path_never_becomes_candidate(self):
        cache_path = self.vault / ".vault-meta/retrieval/chunks.json"
        cache = json.loads(cache_path.read_text())
        cache["pages"]["wiki/../outside.md"] = cache["pages"].pop("wiki/semantic-target.md")
        cache_path.write_text(json.dumps(cache))
        result = self.retrieve("--hybrid", "--ollama-url", self.url, "--ollama-model", "fixture")
        self.assertNotIn("wiki/../outside.md", [item["path"] for item in result["results"]])


if __name__ == "__main__":
    unittest.main()
