import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name)
        (self.vault / "wiki").mkdir()
        (self.vault / "wiki" / "coffee.md").write_text("coffee espresso beans roast aroma", encoding="utf-8")
        (self.vault / "wiki" / "planets.md").write_text("mars orbit planet telescope astronomy", encoding="utf-8")
        self.index = self.vault / ".vault-meta/retrieval/bm25.json"
        self.build()

    def tearDown(self):
        self.temp.cleanup()

    def build(self):
        subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)], check=True, capture_output=True)

    def retrieve(self, query="espresso beans", *extra, env=None):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/obsidian-second-brain.py"), "search", query,
                                 "--vault", str(self.vault), "--json", *extra], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_search_read_refs_use_commonmark_physical_lines(self):
        import retrieval_reads
        page = self.vault / "wiki/coffee.md"
        source = "intro\u2028still intro\fmore\rsecond\rneedle espresso\rfinal"
        page.write_bytes(source.encode())
        self.build()
        item = self.retrieve("espresso")["results"][0]
        ref = item["readRef"]
        result = retrieval_reads.read_page(self.vault, ref["page"], ref["expectedHash"],
                                           start=ref["start"], end=ref["end"], view=ref["view"])
        self.assertEqual((item["lineStart"], item["lineEnd"]), (3, 4))
        self.assertEqual((item["lineStart"], item["lineEnd"]), (result["lineStart"], result["lineEnd"]))
        self.assertTrue(result["text"].startswith("needle espresso"))

    def test_hybrid_search_span_uses_physical_lines(self):
        from module_loading import load_source
        import retrieval_reads
        page = self.vault / "wiki/coffee.md"
        source = "first\rsecond\rneedle espresso\rfinal"
        page.write_bytes(source.encode())
        self.build()
        cli = load_source("physical_line_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
        start, end = source.index("needle"), source.index("\rfinal")
        chunk = {"source": source, "start": start, "end": end}
        with patch.object(cli.RETRIEVAL_MODULE, "semantic_candidates", return_value=[("wiki/coffee.md", 0.9, 0, chunk)]):
            response = cli.search(self.vault.resolve(), "espresso", 10, hybrid=True)
        self.assertTrue(response["results"], response)
        item = response["results"][0]
        ref = item["readRef"]
        result = retrieval_reads.read_page(self.vault, ref["page"], ref["expectedHash"],
                                           start=ref["start"], end=ref["end"], view=ref["view"])
        self.assertEqual((item["lineStart"], item["lineEnd"]), (3, 3))
        self.assertEqual((item["lineStart"], item["lineEnd"]), (result["lineStart"], result["lineEnd"]))

    def test_hybrid_lexical_fallback_spans_use_physical_lines(self):
        from module_loading import load_source
        import retrieval_reads
        cli = load_source("physical_fallback_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
        for separator in ("\u2028", "\f"):
            source = "intro" + separator + "still intro\rsecond\rneedle espresso\rfinal"
            (self.vault / "wiki/coffee.md").write_bytes(source.encode())
            self.build()
            with patch.object(cli.RETRIEVAL_MODULE, "semantic_candidates", return_value=[]):
                item = cli.search(self.vault.resolve(), "espresso", 10, hybrid=True)["results"][0]
            ref = item["readRef"]
            result = retrieval_reads.read_page(self.vault, ref["page"], ref["expectedHash"],
                                               start=ref["start"], end=ref["end"], view=ref["view"])
            self.assertEqual((item["lineStart"], item["lineEnd"]), (3, 4))
            self.assertEqual((item["lineStart"], item["lineEnd"]), (result["lineStart"], result["lineEnd"]))
            self.assertTrue(result["text"].startswith("needle espresso"))

    def test_doctor_coverage_requires_current_cache_identity(self):
        import hashlib
        from module_loading import load_source
        retrieval = load_source("coverage_namespace_retrieval", str(ROOT / "scripts/retrieval.py"))
        chunks = retrieval._chunk_module()
        page = self.vault / "wiki/coffee.md"
        (self.vault / "wiki/planets.md").unlink()
        self.build()
        cli = load_source("coverage_namespace_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
        cache = self.vault / chunks.DEFAULT_CACHE
        cache.parent.mkdir(parents=True, exist_ok=True)
        profile = {"query": "query: ", "document": "passage: "}
        data = {"version": chunks.CACHE_VERSION, "pages": {}, "inputVectors": {"version": 1, "vectors": {}},
                "buildStats": {}, "coverage": {"wiki/coffee.md": hashlib.sha256(page.read_bytes()).hexdigest()},
                "identity": {"model": "old-model", "scheme": chunks.input_scheme(profile), "promptProfile": profile}}
        def write():
            cache.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")))
        write()
        self.assertEqual(retrieval.semantic_cache_coverage(self.vault.resolve()),
                         {"indexed": 1, "total": 1, "stale": 0, "missing": 0})
        capability = cli.doctor(self.vault / "absent.json", None, None, self.vault.resolve(), okf_upgrade=False)["capabilities"]["semanticRerank"]
        self.assertEqual(capability["state"], "supported")
        data["identity"]["scheme"] = "current-strike-mask-raw-unit-pooled-v1"
        write()
        self.assertEqual(retrieval.semantic_cache_coverage(self.vault.resolve()),
                         {"indexed": 0, "total": 1, "stale": 1, "missing": 0})
        capability = cli.doctor(self.vault / "absent.json", None, None, self.vault.resolve(), okf_upgrade=False)["capabilities"]["semanticRerank"]
        self.assertEqual((capability["state"], capability["reason"]), ("stale", "semantic-cache-stale"))
        self.assertIn("stale or incompatible", capability["detail"])
        status = {}
        retrieval._valid_semantic_pages(self.vault.resolve(), "configured-model", "http://127.0.0.1:11434",
                                        1, status=status, follow_cache=True)
        self.assertEqual(status["reason"], "cache-incompatible")

    def test_stray_backtick_does_not_hide_later_projection(self):
        import retrieval_projection
        source = "unmatched ` marker\n\n`literal ~~keep~~` and ~~remove~~ here\n"
        projected = retrieval_projection.current(source)
        self.assertIn("~~keep~~", projected)
        self.assertNotIn("~~remove~~", projected)
        self.assertEqual(len(source), len(projected))

    def test_index_output_cannot_overwrite_user_pages(self):
        note = self.vault / "wiki/quickstart.md"
        note.write_text("sentinel user note\n", encoding="utf-8")
        result = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault), "--index", "wiki/quickstart.md"], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inside .vault-meta/retrieval", result.stderr)
        self.assertEqual(note.read_text(encoding="utf-8"), "sentinel user note\n")
        result = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)], check=True, text=True, capture_output=True)
        self.assertIn("Indexed", result.stdout)

    def test_ranking_and_rebuild_update(self):
        result = self.retrieve()
        self.assertEqual(result["results"][0]["path"], "wiki/coffee.md")
        (self.vault / "wiki" / "coffee.md").unlink()
        self.build()
        result = self.retrieve("espresso")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["fallback"], "navigation")
        (self.vault / "wiki" / "new.md").write_text("espresso beans", encoding="utf-8")
        subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "update", "--vault", str(self.vault)], check=True, capture_output=True)
        self.assertEqual(self.retrieve()["results"][0]["path"], "wiki/new.md")

    def test_canonical_title_outranks_dated_snapshots_for_undated_query(self):
        canonical = self.vault / "wiki/cashflow-manager.md"
        canonical.write_text(
            "---\ntype: project\ntitle: Cashflow Manager\n---\n"
            "# Cashflow Manager\nCanonical design, services, and architecture.\n",
            encoding="utf-8",
        )
        for date in ("2026-09-14", "2026-09-15", "2026-09-16"):
            snapshot = self.vault / f"wiki/cashflow-manager-{date}.md"
            snapshot.write_text(
                f"---\ntype: note\ntitle: Cashflow Manager session {date}\n---\n"
                + ("cashflow manager " * 8) + f"\nSession snapshot {date}.\n",
                encoding="utf-8",
            )
        self.build()

        undated = self.retrieve("cashflow manager")
        undated_pages = [item["path"] for item in undated["results"]]
        canonical_rank = next((rank for rank, page in enumerate(undated_pages, 1)
                               if page.endswith("wiki/cashflow-manager.md")), None)
        self.assertIsNotNone(canonical_rank, undated)
        self.assertLessEqual(canonical_rank, 3, undated)

        dated = self.retrieve("cashflow manager 2026-09-15")
        self.assertEqual(dated["results"][0]["path"], "wiki/cashflow-manager-2026-09-15.md")
        self.assertEqual(dated["results"][0]["match"], "exact-date")

    def test_quoted_query_and_search_bounds(self):
        query = '"espresso beans"'
        quoted = self.retrieve(query)
        self.assertEqual(quoted["query"], query)
        self.assertEqual(quoted["results"][0]["path"], "wiki/coffee.md")
        self.assertEqual(self.retrieve("coffee mars", "--limit", "1")["results"][0]["path"], "wiki/coffee.md")
        self.assertEqual(len(self.retrieve("coffee mars", "--limit", "1")["results"]), 1)
        self.assertEqual(self.retrieve("coffee mars", "--limit", "0")["results"], [])
        oversized = self.retrieve("x" * 4001)
        self.assertEqual(oversized["fallback"], "navigation")
        self.assertEqual(oversized["results"], [])
        self.assertIn("4000", oversized["reason"])

    def test_missing_and_corrupt_index_fall_back(self):
        self.index.unlink()
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        self.index.parent.mkdir(parents=True, exist_ok=True)
        self.index.write_text("{bad", encoding="utf-8")
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        huge = {"version": 1, "documents": 1, "lengths": {"wiki/coffee.md": 10**200},
                "terms": {"espresso": {"wiki/coffee.md": 1}}}
        self.index.write_text(json.dumps(huge), encoding="utf-8")
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        self.assertNotIn("Traceback", result["reason"])

    def test_index_excludes_reserved_and_hidden_pages(self):
        excluded = ["index.md", "log.md", "_plan.md", ".raw/private.md", "topic/.hidden/page.md"]
        for relative in excluded:
            path = self.vault / "wiki" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("confidential secretword", encoding="utf-8")
        self.build()
        data = json.loads(self.index.read_text(encoding="utf-8"))
        self.assertEqual(set(data["lengths"]), {"wiki/coffee.md", "wiki/planets.md"})
        result = self.retrieve("secretword")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["fallback"], "navigation")

        outside = self.vault / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("outsideword", encoding="utf-8")
        (self.vault / "wiki" / "escape").symlink_to(outside, target_is_directory=True)
        self.build()
        data = json.loads(self.index.read_text(encoding="utf-8"))
        self.assertFalse(any("secret.md" in page for page in data["lengths"]))

    def test_forged_index_paths_never_print(self):
        forged = json.loads(self.index.read_text())
        forged["documents"] = 1
        forged["lengths"] = {"wiki/../.env": 1}
        forged["terms"] = {"leak": {"wiki/../.env": 1}}
        forged["sourceHashes"] = {"wiki/../.env": "0" * 64}
        self.index.write_text(json.dumps(forged), encoding="utf-8")
        result = self.retrieve("leak")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])

    def test_index_cache_parent_swap_cannot_redirect_write(self):
        outside = self.vault / "outside"
        outside.mkdir()
        cache_dir = self.index.parent
        sentinel = outside / "bm25.json"
        sentinel.write_text("unchanged", encoding="utf-8")
        spec = importlib.util.spec_from_file_location("bm25_index_swap", ROOT / "scripts/bm25-index.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        real_open = os.open
        swapped = False

        def swap_cache_before_temp_open(path, *args, **kwargs):
            nonlocal swapped
            if isinstance(path, str) and path.startswith("bm25.json.") and path.endswith(".tmp") and not swapped:
                swapped = True
                shutil.rmtree(cache_dir)
                cache_dir.symlink_to(outside, target_is_directory=True)
            return real_open(path, *args, **kwargs)

        # The pinned directory was removed, so the build fails instead of following the new symlink.
        with patch.object(os, "open", swap_cache_before_temp_open), self.assertRaises(OSError):
            module.build(self.vault)
        self.assertTrue(swapped)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(list(outside.glob("*.tmp")), [])

    def test_index_symlinked_cache_and_output_are_refused_and_temp_symlink_is_ignored(self):
        outside = self.vault / "outside"
        outside.mkdir()
        sentinel = outside / "bm25.json"
        sentinel.write_text("unchanged", encoding="utf-8")
        cache_dir = self.vault / ".vault-meta/retrieval"
        shutil.rmtree(cache_dir)
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        cache_dir.symlink_to(outside, target_is_directory=True)
        result = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")
        cache_dir.unlink()
        cache_dir.mkdir()
        temp_link = cache_dir / "bm25.json.tmp"
        temp_link.symlink_to(sentinel)
        # A symlink under a temp name is never followed or deleted, and no longer blocks the build.
        result = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")
        self.assertTrue(temp_link.is_symlink())
        temp_link.unlink()
        (cache_dir / "bm25.json").unlink()
        cache_link = cache_dir / "bm25.json"
        cache_link.symlink_to(sentinel)
        result = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "unchanged")


if __name__ == "__main__":
    unittest.main()
