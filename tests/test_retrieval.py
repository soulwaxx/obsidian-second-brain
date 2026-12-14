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

    def test_exact_first_alias_backfill_and_primary_scores(self):
        from module_loading import load_source
        indexer = load_source("tier_indexer", str(ROOT / "scripts/bm25-index.py"))
        (self.vault / "wiki/exact.md").write_text("# User\nuser", encoding="utf-8")
        (self.vault / "wiki/alias.md").write_text("getUserName " * 30 + "東京大学院", encoding="utf-8")
        (self.vault / "wiki/ordinary.md").write_text("get user name", encoding="utf-8")
        self.build()
        data = indexer.load_index(self.index)
        self.assertEqual(data["lengths"]["wiki/alias.md"], 31)
        self.assertNotIn("wiki/alias.md", data["terms"]["user"])
        self.assertEqual(data["aliasTerms"]["user"]["wiki/alias.md"], 30)
        primary, extra = indexer.query_groups(data, "user")
        self.assertIn("wiki/exact.md", [p for p, _ in primary])
        self.assertIn("wiki/alias.md", [p for p, _ in extra])
        before = dict(primary)
        data["aliasTerms"] = {}
        self.assertEqual(dict(indexer.query_groups(data, "user")[0]), before)
        self.assertEqual(self.retrieve("user")["results"][0]["path"], "wiki/exact.md")
        self.assertIn("wiki/ordinary.md", [x["path"] for x in self.retrieve("getUserName")["results"]])
        self.assertIn("wiki/alias.md", [x["path"] for x in self.retrieve("大学")["results"]])

    def test_dotted_i_title_preserves_canonical_date_precedence(self):
        (self.vault / 'wiki/istanbul.md').write_text('# İstanbul\n\n## 2026-05-01\nDated evidence.\n', encoding='utf-8')
        self.build()
        found = next(x for x in self.retrieve('İstanbul 2026-05-01')['results'] if x['path'] == 'wiki/istanbul.md')
        self.assertEqual(found['match'], 'canonical-date-section')

    def test_dated_promotion_and_result_limit_skip_missing_indexed_pages(self):
        for name in ('user-2026-05-01', 'user-session-2026-05-01', 'background'):
            (self.vault / f'wiki/{name}.md').write_text('user session 2026-05-01', encoding='utf-8')
        missing = self.vault / 'wiki/user-session-2026-05-01.md'
        self.build()
        missing.unlink()
        result = self.retrieve('user session 2026-05-01', '--limit', '1')
        self.assertEqual(len(result['results']), 1)
        self.assertEqual(result['results'][0]['path'], 'wiki/user-2026-05-01.md')
        self.assertEqual(result['results'][0]['match'], 'exact-date')
        self.assertEqual(result['freshness'], 'stale')

    def test_alias_only_date_filename_cannot_jump_primary(self):
        (self.vault / "wiki/exact.md").write_text("user", encoding="utf-8")
        (self.vault / "wiki/user-2026-05-01.md").write_text("getUserName", encoding="utf-8")
        self.build()
        results = self.retrieve("user 2026-05-01")["results"]
        self.assertEqual([x["path"] for x in results], ["wiki/exact.md", "wiki/user-2026-05-01.md"])
        self.assertEqual(results[1]["match"], "bm25")

    def test_alias_index_validation(self):
        from module_loading import load_source
        indexer = load_source("alias_validation_indexer", str(ROOT / "scripts/bm25-index.py"))
        from bm25_history import encode, encode_primary, pointer, sidecar_name
        data = json.loads(self.index.read_text())
        slot = data["history"]["slot"]
        sidecar = self.index.with_name(sidecar_name(self.index.name, slot))
        historical = json.loads(sidecar.read_bytes())
        for history, valid in ((False, data), (True, historical)):
            for invalid in (None, {"directory": {"word": [0, 1]}, "records": ""},
                            {"directory": {}, "records": "*"}):
                with self.subTest(history=history, invalid=invalid):
                    forged = dict(valid)
                    if invalid is None:
                        forged.pop("aliasTerms")
                    else:
                        forged["aliasTerms"] = invalid
                    if history:
                        payload = encode(forged)
                        sidecar.write_bytes(payload)
                        self.index.write_bytes(encode_primary(data, pointer(slot, payload)))
                    else:
                        self.index.write_bytes(encode_primary(forged, data["history"]))
                    with self.assertRaisesRegex(ValueError, "posting"):
                        indexer.load_index(self.index, historical=history)

    def test_unicode_lexical_keys_and_original_refs(self):
        import hashlib
        import retrieval_reads
        page = self.vault / "wiki/unicode.md"
        source = "# Mixed Notes\nUnrelated lead.\n\nCafe\u0301 at 東京大学院 uses getUserName and snake_case.\n"
        page.write_text(source, encoding="utf-8")
        (self.vault / "wiki/composed.md").write_text("Café Ｆｏｏ", encoding="utf-8")
        self.build()
        for query in ("Café", "Cafe\u0301", "大学", "getUserName", "user", "name", "snake", "case", "snake_case"):
            with self.subTest(query=query):
                item = next(item for item in self.retrieve(query)["results"] if item["path"] == "wiki/unicode.md")
                ref = item["readRef"]
                self.assertEqual(ref["expectedHash"], hashlib.sha256(source.encode()).hexdigest())
                result = retrieval_reads.read_page(self.vault, ref["page"], ref["expectedHash"],
                                                   start=ref["start"], end=ref["end"], view=ref["view"])
                self.assertIn("Cafe\u0301 at 東京大学院", result["text"])
                self.assertEqual(source[ref["start"]:ref["end"]], result["text"])
        self.assertIn("wiki/composed.md", [item["path"] for item in self.retrieve("Cafe\u0301")["results"]])
        self.assertIn("wiki/composed.md", [item["path"] for item in self.retrieve("foo")["results"]])

    def test_normalized_title_and_dated_ranking(self):
        (self.vault / "wiki/cafe-2026-05-01.md").write_text("# Café session\nA dated note.\n", encoding="utf-8")
        (self.vault / "wiki/cafe.md").write_text("# Café\nCurrent note.\n## 2026-05-01\n大学 evidence.\n", encoding="utf-8")
        self.build()
        self.assertEqual(self.retrieve("Cafe\u0301")["results"][0]["path"], "wiki/cafe.md")
        results = self.retrieve("Cafe\u0301 大学 2026-05-01")["results"]
        canonical = next(item for item in results if item["path"] == "wiki/cafe.md")
        self.assertEqual(canonical["match"], "canonical-date-section")
        self.assertIn("大学 evidence", canonical["excerpt"])

    def test_compatibility_date_routes_history_without_semantics(self):
        import hashlib
        from module_loading import load_source
        import retrieval_reads
        source = "# Café\nCurrent.\n## ２０２６－０５－１２\n~~historic evidence~~\n"
        (self.vault / "wiki/cafe.md").write_text(source, encoding="utf-8")
        (self.vault / "wiki/café-２０２６－０５－１２.md").write_text("# Snapshot\nHistoric evidence.\n", encoding="utf-8")
        self.build()
        cli = load_source("compat_date_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
        for date in ("2026-05-12", "２０２６－０５－１２"):
            with self.subTest(date=date), patch.object(cli.RETRIEVAL_MODULE, "semantic_candidates") as semantic:
                response = cli.search(self.vault.resolve(), "café historic " + date, 10, hybrid=True)
                semantic.assert_not_called()
                self.assertEqual(response["view"], "historical")
                self.assertEqual(response["fallbackReason"], "date-query")
                self.assertEqual(response["results"][0]["match"], "exact-date")
                item = next(item for item in response["results"] if item["path"] == "wiki/cafe.md")
                self.assertEqual(item["match"], "canonical-date-section")
                ref = item["readRef"]
                self.assertEqual(ref["view"], "raw")
                self.assertEqual(ref["expectedHash"], hashlib.sha256(source.encode()).hexdigest())
                read = retrieval_reads.read_page(self.vault, ref["page"], ref["expectedHash"],
                                                 start=ref["start"], end=ref["end"], view=ref["view"])
                self.assertEqual(read["text"], source[ref["start"]:ref["end"]])
                self.assertIn("~~historic evidence~~", read["text"])

    def test_unicode_camel_aliases(self):
        from retrieval_tokenizer import split_tokens, whole_tokens
        text = "caféPrice HTTPServer snake_case 東京大学"
        self.assertEqual(whole_tokens(text), ["caféprice", "httpserver", "snake_case", "東京大学"])
        self.assertEqual(split_tokens(text), (whole_tokens(text), ["café", "price", "http", "server", "snake", "case", "東京", "京大", "大学"]))
        (self.vault / "wiki/camel.md").write_text("caféPrice", encoding="utf-8")
        self.build()
        for query in ("caféPrice", "price", "café"):
            self.assertIn("wiki/camel.md", [item["path"] for item in self.retrieve(query)["results"]])

    def test_old_lexical_index_rejected_then_rebuilt(self):
        data = json.loads(self.index.read_text())
        data["version"] = 1
        self.index.write_text(json.dumps(data))
        self.assertEqual(self.retrieve("espresso")["fallback"], "navigation")
        self.build()
        self.assertNotEqual(json.loads(self.index.read_text())["version"], 1)
        self.assertEqual(self.retrieve("espresso")["results"][0]["path"], "wiki/coffee.md")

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
        valid = json.loads(self.index.read_text())
        self.index.unlink()
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        self.index.parent.mkdir(parents=True, exist_ok=True)
        self.index.write_text("{bad", encoding="utf-8")
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        huge = valid
        huge["lengths"]["wiki/coffee.md"] = 10**200
        self.index.write_text(json.dumps(huge), encoding="utf-8")
        result = self.retrieve()
        self.assertEqual(result["fallback"], "navigation")
        self.assertIn("wiki/index.md navigation", result["reason"])
        self.assertIn("malformed document lengths", result["reason"])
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
