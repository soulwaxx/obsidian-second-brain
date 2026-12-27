"""The retrieval policy in the semantic cache, semantic ranking and the background refresh."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source
import retrieval_policy

C = load_source("policy_semantic_chunks", str(SCRIPTS / "semantic-chunks.py"))
R = load_source("policy_semantic_retrieval", str(SCRIPTS / "retrieval.py"))

DEAD = "http://127.0.0.1:1"
SECRET_VECTOR = [0.8765625, 0.4321875]
PLAIN_VECTOR = [0.5, 0.25]


class Handler(BaseHTTPRequestHandler):
    """Texts containing "secret" get a recognizable vector; the query is closest to it."""

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, {"models": [{"name": name, "model": name, "digest": "v1-" + name}
                                    for name in ("model-a", "model-b")]})

    def do_POST(self):
        inputs = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
        state = self.server.state
        state["inputs"].extend(inputs)
        if state["fail"] and any(state["fail"] in value for value in inputs):
            self.reply(503, {"error": "unavailable"})
            return
        if state["hook"]:
            state["hook"](inputs)
        self.reply(200, {"embeddings": [SECRET_VECTOR if "secret" in value or value == "query" else PLAIN_VECTOR
                                        for value in inputs]})

    def log_message(self, *_):
        pass


class PolicySemanticTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.vault = Path(temporary.name).resolve() / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        environment = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.vault.parent / "state"),
                                              "PYTHONDONTWRITEBYTECODE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.state = self.state = {"inputs": [], "fail": None, "hook": None}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def page(self, name, body, policy=None):
        line = f"x-osb-retrieval: {policy}\n" if policy else ""
        (self.vault / "wiki" / f"{name}.md").write_text(
            f"---\ntype: concept\n{line}---\n\n# {name.title()}\n\n{body}\n", encoding="utf-8")

    def exclude(self, name, policy="no-search"):
        path = self.vault / "wiki" / f"{name}.md"
        path.write_text(path.read_text().replace("type: concept\n", f"type: concept\nx-osb-retrieval: {policy}\n"))

    def build(self, model="model-a", url=None, **options):
        return C.build(self.vault, url or self.url, model, **options)

    def path(self, name=None):
        return self.vault / (name or C.DEFAULT_CACHE)

    def cache(self, name=None):
        return json.loads(self.path(name).read_text(encoding="utf-8"))

    def assert_absent(self, text, *names):
        """Neither the page's words nor its vectors are anywhere in the cache files."""
        for name in names or (C.DEFAULT_CACHE,):
            raw = self.path(name).read_text(encoding="utf-8")
            self.assertNotIn(text, raw)
            self.assertNotIn(str(SECRET_VECTOR[0]), raw)

    def sent(self, text):
        return any(text in value for value in self.state["inputs"])

    def test_excluded_pages_never_reach_the_endpoint_or_cache(self):
        self.page("allowed", "allowedword")
        self.page("recall", "recallword", "no-recall")
        self.page("hidden", "secret hiddenword", "no-search")
        self.page("gone", "secret goneword", "withdrawn")
        self.page("typo", "secret typoword", "no-serch")
        result = self.build()
        self.assertEqual((result["indexed"], result["deferred"]), (2, []))
        self.assertTrue(self.sent("recallword"))
        self.assertFalse(self.sent("secret"))
        cache = self.cache()
        self.assertEqual(set(cache["pages"]), {"wiki/allowed.md", "wiki/recall.md"})
        self.assertEqual(set(cache["coverage"]), set(cache["pages"]))
        self.assertEqual(len(cache["inputVectors"]["vectors"]),
                         len({key for entry in cache["pages"].values() for key in entry["inputHashes"]}))
        self.assert_absent("secret")

    def test_offline_cleanup_drops_the_page_and_keeps_shared_vectors(self):
        shared = "Shared paragraph."
        self.page("allowed", f"{shared}\n\nallowedword")
        self.page("hidden", f"{shared}\n\nsecret hiddenword")
        self.build(max_chars=80, target_chars=40)
        before = self.cache()["inputVectors"]["vectors"]
        self.exclude("hidden")
        self.state["inputs"].clear()
        result = self.build(url=DEAD, timeout=0.2, max_chars=80, target_chars=40)
        self.assertEqual((result["deferred"], result["reused"]), ([], 1))
        cache = self.cache()
        self.assertEqual(set(cache["pages"]), {"wiki/allowed.md"})
        self.assert_absent("secret")
        self.assertIn(C.sha256(shared + "\n"), cache["inputVectors"]["vectors"])
        self.assertLess(len(cache["inputVectors"]["vectors"]), len(before))

    def test_cleanup_happens_before_the_endpoint_can_fail_the_build(self):
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword")
        self.build()
        self.exclude("hidden")
        with patch.object(C, "model_digest", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.build()
        self.assert_absent("secret")

    def test_removing_the_policy_restores_the_page(self):
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword", "withdrawn")
        self.build()
        self.page("hidden", "secret hiddenword")
        self.assertEqual(self.build()["indexed"], 1)
        self.assertEqual(set(self.cache()["pages"]), {"wiki/allowed.md", "wiki/hidden.md"})

    def candidates(self):
        return [item[0] for item in R.semantic_candidates("query", self.vault, self.url, "model-a", 5)]

    def test_exclusion_after_the_build_yields_no_candidate(self):
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword")
        self.build()
        self.assertEqual(self.candidates(), ["wiki/hidden.md", "wiki/allowed.md"])
        self.exclude("hidden")
        self.assertEqual(self.candidates(), ["wiki/allowed.md"])

    def test_a_cache_holding_excluded_content_is_never_used(self):
        """A cache written by a package without the policy matches the live hash of an excluded page."""
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword", "no-search")
        with patch.object(retrieval_policy, "discoverable", return_value=True):
            self.build()
            _, stale = R._valid_semantic_pages(self.vault, "model-a", self.url, 5)
        self.assertEqual(set(stale), {"wiki/allowed.md", "wiki/hidden.md"})
        coverage = {}
        _, pages = R._valid_semantic_pages(self.vault, "model-a", self.url, 5, coverage)
        self.assertEqual(set(pages), {"wiki/allowed.md"})
        self.assertEqual(coverage, {"indexed": 1, "total": 1, "stale": 0, "missing": 0})
        with patch.object(R, "MAX_SEMANTIC_CANDIDATES", 1):
            ranked = R.score_semantic_pages(stale, SECRET_VECTOR, self.vault)
        self.assertEqual([item[0] for item in ranked], ["wiki/allowed.md"])

        semantic = [(page, 1.0, 0, chunks[0]) for page, chunks in sorted(stale.items(), reverse=True)]
        for lexical in ([], [("wiki/hidden.md", 1.0), ("wiki/allowed.md", 0.5)]):
            output = R.hybrid_results("hiddenword", {}, self.vault, lexical, self.url, "model-a", 5, 1,
                                      semantic=semantic)
            self.assertEqual([item["page"] for item in output], ["wiki/allowed.md"])
        output = R.hybrid_results("hiddenword", {}, self.vault, [("wiki/hidden.md", 1.0)], self.url, "model-a", 5, 5,
                                  semantic=[])
        self.assertEqual(output, [])

    def test_dated_matches_ignore_excluded_pages(self):
        section = "## Events 2025-01-02\n\nlaunch happened."
        self.page("project", section)
        self.page("canonical", section, "no-search")
        self.page("meeting-2025-01-02", "notes")
        self.page("meeting-room-2025-01-02", "notes", "withdrawn")
        data = {"titles": {"wiki/project.md": ["project"], "wiki/canonical.md": ["project"]}}
        date = R.projection.ISO_DATE.search("2025-01-02")

        def matches(query, *pages):
            return R.dated_matches(data, [(f"wiki/{page}.md", 1.0) for page in pages], query, date, self.vault)

        self.assertEqual(matches("project launch 2025-01-02", "project", "canonical"), (set(), {"wiki/project.md"}))
        # The excluded, more specific note must not suppress the allowed one.
        self.assertEqual(matches("meeting room 2025-01-02", "meeting-2025-01-02", "meeting-room-2025-01-02"),
                         ({"wiki/meeting-2025-01-02.md"}, set()))

    def test_exclusion_during_a_build_stops_sending_and_is_not_published_or_deferred(self):
        units = "\n\n".join(f"secret part{number} " + "x" * 60 for number in range(4))
        self.page("apage", units)
        self.page("bpage", "secret laterword")
        self.page("cpage", "allowedword")

        def exclude(inputs):
            self.state["hook"] = None
            self.exclude("apage")
            self.exclude("bpage")

        self.state["hook"] = exclude
        result = self.build(batch_size=1, max_chars=80, target_chars=40)
        self.assertEqual(result["deferred"], [])
        self.assertFalse(self.sent("part3"))
        self.assertFalse(self.sent("laterword"))
        self.assertEqual(set(self.cache()["pages"]), {"wiki/cpage.md"})
        self.assert_absent("secret")

    def test_exclusion_after_the_last_request_is_not_published(self):
        self.page("apage", "secret firstword")
        self.page("bpage", "allowedword")

        def exclude(inputs):
            if any("allowedword" in value for value in inputs):
                self.exclude("apage")

        self.state["hook"] = exclude
        result = self.build()
        self.assertEqual(result["deferred"], [])
        self.assertTrue(self.sent("firstword"))
        self.assertEqual(set(self.cache()["pages"]), {"wiki/bpage.md"})
        self.assert_absent("secret")

    def start_migration(self):
        """Served cache for model-a; model-b work file holds all but the page the service fails on."""
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword")
        self.page("slow", "slowword")
        self.build()
        self.state["fail"] = "slowword"
        self.assertEqual(self.build("model-b")["migration"], "in-progress")

    def test_pending_migration_cleans_the_served_and_work_caches(self):
        self.start_migration()
        self.assertEqual(C.excluded_in_cache(self.vault), 0)
        self.exclude("hidden")
        self.assertEqual(C.excluded_in_cache(self.vault), 1)
        self.assertEqual(C.purge_excluded(self.vault), 1)
        self.assertEqual(C.excluded_in_cache(self.vault), 0)
        self.assert_absent("secret", C.DEFAULT_CACHE, C.NEXT_CACHE)
        self.assertEqual(C.read_identity(self.path())["model"], "model-a")
        self.assertEqual(set(self.cache()["pages"]), {"wiki/allowed.md", "wiki/slow.md"})
        self.assertEqual(self.build("model-b")["migration"], "in-progress")
        self.state["fail"] = None
        self.assertEqual(self.build("model-b")["migration"], "complete")
        self.assertFalse(self.path(C.NEXT_CACHE).exists())

    def test_a_page_excluded_during_a_pending_migration_build_leaves_the_served_cache(self):
        self.start_migration()
        self.page("zlast", "lastword")
        self.state["hook"] = lambda inputs: self.exclude("hidden") if any("lastword" in value for value in inputs) else None
        result = self.build("model-b")
        self.assertEqual((result["migration"], result["deferred"]), ("in-progress", ["wiki/slow.md"]))
        self.assert_absent("secret", C.DEFAULT_CACHE, C.NEXT_CACHE)
        self.assertEqual(C.read_identity(self.path())["model"], "model-a")

    def test_an_excluded_page_does_not_hold_back_the_switch(self):
        self.page("apage", "secret firstword")
        self.page("bpage", "allowedword")
        self.build()
        self.state["hook"] = lambda inputs: self.exclude("apage") if any("allowedword" in value for value in inputs) else None
        self.assertEqual(self.build("model-b")["migration"], "complete")
        self.assert_absent("secret")

    def test_migration_does_not_parse_the_served_cache_when_nothing_needs_removal(self):
        self.page("never", "secret neverword", "withdrawn")
        self.start_migration()
        with patch.object(C, "_load_cache", wraps=C._load_cache) as load:
            self.build("model-b")
        self.assertEqual({call.args[0] for call in load.call_args_list}, {self.path(C.NEXT_CACHE)})

    def test_coverage_counts_discoverable_pages_only(self):
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword", "no-search")
        self.build()
        full = {"indexed": 1, "total": 1, "stale": 0, "missing": 0}
        self.assertEqual(R.semantic_cache_coverage(self.vault), full)
        coverage = {}
        R._valid_semantic_pages(self.vault, "model-a", self.url, 5, coverage)
        self.assertEqual(coverage, full)
        self.exclude("allowed")
        self.assertEqual(C.excluded_in_cache(self.vault), 1)
        self.assertEqual(R.semantic_cache_coverage(self.vault), {"indexed": 0, "total": 0, "stale": 0, "missing": 0})

    def test_a_page_moved_and_excluded_leaves_no_text_under_its_old_path(self):
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword")
        self.build()
        self.exclude("hidden")
        (self.vault / "wiki/hidden.md").rename(self.vault / "wiki/moved.md")
        self.assertEqual(C.excluded_in_cache(self.vault), 1)
        self.assertEqual(C.purge_excluded(self.vault), 1)
        self.assertNotIn("hiddenword", self.path().read_text(encoding="utf-8"))
        self.assertIn("allowedword", self.path().read_text(encoding="utf-8"))

    def test_missing_files_alone_never_empty_the_cache(self):
        for number in range(4):
            self.page(f"page{number}", f"allowedword{number}\n\n## Sources\n\nunique{number}")
        self.build()
        before = self.path().read_bytes()
        for step in ("partial", "partial with an unrelated excluded page", "empty wiki", "no wiki"):
            if step == "partial":
                for number in range(1, 4):
                    (self.vault / f"wiki/page{number}.md").unlink()
            elif step.startswith("partial with"):
                self.page("other", "secret\n\n## Sources\n\nelsewhere", "withdrawn")
            elif step == "empty wiki":
                for path in (self.vault / "wiki").iterdir():
                    path.unlink()
            else:
                (self.vault / "wiki").rmdir()
            with self.subTest(step=step):
                self.assertEqual(C.purge_excluded(self.vault), 0)
                self.assertEqual(self.path().read_bytes(), before)

    def test_excluded_in_cache_is_unknown_without_a_coverage_header_and_does_not_parse(self):
        self.assertEqual(C.excluded_in_cache(self.vault), 0)
        self.page("hidden", "secret hiddenword")
        self.build()
        self.exclude("hidden")
        with patch.object(C, "_load_cache", side_effect=AssertionError("full parse")):
            self.assertEqual(C.excluded_in_cache(self.vault), 1)
            legacy = self.cache()
            del legacy["coverage"]
            self.path().write_text(json.dumps(legacy), encoding="utf-8")
            self.assertIsNone(C.excluded_in_cache(self.vault))
        self.assertEqual(C.purge_excluded(self.vault), 1)
        self.assert_absent("secret")

    def refresh(self, url):
        config = self.vault.parent / "properties.json"
        config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"semantic": {
            "enabled": True, "refresh": True, "model": "model-a", "ollamaUrl": url, "promptProfile": "none"}}}))
        result = subprocess.run([sys.executable, str(SCRIPTS / "semantic_refresh.py"), "run", "--vault", str(self.vault),
                                 "--config", str(config)], text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_refresh_cleans_the_cache_and_does_not_restart_for_excluded_pages(self):
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        (self.vault / ".gitignore").write_text(".vault-meta/\n", encoding="utf-8")
        self.page("allowed", "allowedword")
        self.page("hidden", "secret hiddenword")
        self.page("other", "secret otherword")
        self.build()
        self.exclude("hidden")
        offline = self.refresh(DEAD)
        self.assertEqual((offline["status"], offline["purged"]), ("unavailable", 1))
        self.assertEqual(set(self.cache()["pages"]), {"wiki/allowed.md", "wiki/other.md"})
        self.exclude("other")
        self.state["inputs"].clear()
        online = self.refresh(self.url)
        self.assertEqual((online["status"], online["purged"]), ("current", 1))
        self.assertEqual(self.refresh(self.url), {"status": "current"})
        self.assertEqual(self.state["inputs"], [])
        self.assert_absent("secret")


if __name__ == "__main__":
    unittest.main()
