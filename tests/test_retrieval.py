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


class SearchLifecycleTests(unittest.TestCase):
    def setUp(self):
        from module_loading import load_source
        import search_lifecycle
        self.lifecycle = search_lifecycle
        self.cli = load_source("lifecycle_search_tests", str(ROOT / "scripts/obsidian-second-brain.py"))
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def page(self, name, extra="", text="needle 2026-01-01"):
        page = self.vault / 'wiki' / name
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f'---\ntype: note\n{extra}---\n{text}\n', encoding='utf-8')
        return page

    def annotations(self, name='old.md'):
        return self.lifecycle.declarations(self.vault, 'wiki/' + name, (self.vault / 'wiki' / name).read_text())

    def test_dates_follow_report_rules(self):
        from datetime import datetime, timezone
        now = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        (self.vault / 'wiki/index.md').write_text('---\nokf_version: "0.3"\n---\n')
        for value, expected in [('2026-05-31', 'stale'), ('2026-06-01', 'current-through-as-of'),
                                ('2026-06-01T12:00:00+02:00', 'current-through-as-of'),
                                ('2026-06-01T11:59:59+02:00', 'stale'),
                                ('2026-06-01T12:00:00.0000001+02:00', 'current-through-as-of'),
                                ('yesterday', 'unknown'), ('2026-06-01T09:00:00', 'unknown')]:
            with self.subTest(value=value):
                page = self.page('old.md', f'stale_after: {value}\n')
                result = self.lifecycle.declarations(self.vault, 'wiki/old.md', page.read_text(), now=now)
                self.assertEqual(result['staleAfter']['state'], expected)
        (self.vault / 'wiki/index.md').unlink()
        page = self.page('old.md', 'stale_after: 2026-06-01T00:00:00+02:00\n')
        self.assertEqual(self.lifecycle.declarations(self.vault, 'wiki/old.md', page.read_text(), now=now)['staleAfter']['state'], 'current-through-as-of')
        self.assertNotIn('staleAfter', self.lifecycle.declarations(self.vault, 'wiki/old.md', '---\ntype: note\n---\n'))

    def test_blank_dates_and_invalid_root_version(self):
        from datetime import datetime, timezone
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        index = self.vault / 'wiki/index.md'
        for root, blank_is_absent in [('---\nokf_version: "0.3"\n---\n', True),
                                      ('---\nokf_version: "0.2"\n---\n', False),
                                      ('---\nokf_version:\n---\n', False),
                                      ('---\ntype: index\n---\n', False)]:
            index.write_text(root)
            for value in ('', 'null', '""', '"   "'):
                with self.subTest(root=root, value=value):
                    page = self.page('old.md', f'status: stable\nstale_after: {value}\n')
                    source = page.read_text()
                    declarations = self.lifecycle.declarations(self.vault, 'wiki/old.md', source, now=now)
                    assessment = self.lifecycle.recall_assessment(source, budget=self.lifecycle.Budget(), vault=self.vault)
                    self.assertEqual('staleAfter' not in declarations, blank_is_absent)
                    self.assertEqual(assessment['hasStaleAfter'], not blank_is_absent)
                    if not blank_is_absent:
                        self.assertEqual(declarations['staleAfter']['state'], 'unknown')
        index.write_text('---\nokf_version:\n---\n')
        page = self.page('old.md', 'stale_after: 2999-01-01\n')
        self.assertEqual(self.lifecycle.declarations(self.vault, 'wiki/old.md', page.read_text(), now=now)['staleAfter']['state'], 'unknown')
        index.unlink()
        self.assertEqual(self.lifecycle.declarations(self.vault, 'wiki/old.md', page.read_text(), now=now)['staleAfter']['state'], 'current-through-as-of')
        blank = self.page('old.md', 'status: stable\nstale_after: null\n').read_text()
        with patch.object(self.lifecycle, '_version', return_value=(None, 'cap')):
            self.assertTrue(self.lifecycle.recall_assessment(blank, budget=self.lifecycle.Budget(), vault=self.vault)['hasStaleAfter'])
            self.assertEqual(self.lifecycle.declarations(self.vault, 'wiki/old.md', blank)['staleAfter']['state'], 'unknown')

    def test_blank_recall_and_declarations_share_query_version_lookup(self):
        (self.vault / 'wiki/index.md').write_text('---\nokf_version: "0.3"\n---\n')
        self.page('one.md', 'status: stable\nstale_after: null\n')
        self.page('two.md', 'status: stable\nstale_after: ""\n')
        self.cli.INDEX_MODULE.build(self.vault)
        assessments = {}
        with patch.object(self.lifecycle, '_lookup', wraps=self.lifecycle._lookup) as lookup:
            found = self.cli.search(self.vault, 'needle', 10, hybrid=False, fresh_only=True,
                                    _recall_assessments=assessments)
        self.assertEqual(len(found['results']), 2)
        self.assertTrue(all(not entry['hasStaleAfter'] for entry in assessments.values()))
        self.assertEqual(sum(call.kwargs.get('root_index', False) for call in lookup.call_args_list), 1)

    def test_replacement_resolution_and_cycles(self):
        self.page('nested/old.md', 'status: deprecated\nsuperseded_by: ../new.md\n')
        self.page('new.md', 'status: stable\n')
        self.assertEqual(self.annotations('nested/old.md')['replacement'], {'declared': '../new.md', 'target': 'wiki/new.md', 'state': 'resolved'})
        self.page('nested/old.md', 'superseded_by: new.md\n')
        self.assertEqual(self.annotations('nested/old.md')['replacement']['target'], 'wiki/new.md')
        self.page('nested/old.md', 'superseded_by: ../new.md\n')
        self.page('new.md', 'superseded_by: /nested/old.md\n')
        self.assertEqual(self.annotations('nested/old.md')['replacement']['state'], 'cycle')
        self.page('new.md', 'superseded_by: /new.md\n')
        self.assertEqual(self.annotations('new.md')['replacement']['state'], 'cycle')
        for value, state in [('missing.md', 'missing'), ('https://example.test/x', 'external'),
                             ('../../outside.md', 'external'), ('/index.md', 'unsafe'), ('/hidden/.private.md', 'unsafe')]:
            with self.subTest(value=value):
                self.page('nested/old.md', f'superseded_by: {value}\n')
                self.assertEqual(self.annotations('nested/old.md')['replacement']['state'], state)
        self.page('a.md')
        self.page('old.md', 'superseded_by: /a.md\n')
        with patch.object(self.lifecycle, '_matches', return_value=['a.md', 'A.md']):
            self.assertEqual(self.annotations()['replacement']['state'], 'ambiguous')
        (self.vault / 'wiki/link.md').symlink_to(self.vault / 'wiki/new.md')
        self.page('old.md', 'superseded_by: /link.md\n')
        self.assertEqual(self.annotations()['replacement']['state'], 'unsafe')
        (self.vault / 'wiki/dirlink').symlink_to(self.vault / 'wiki/nested', target_is_directory=True)
        self.page('old.md', 'superseded_by: /dirlink/old.md\n')
        self.assertEqual(self.annotations()['replacement']['state'], 'unsafe')
        os.link(self.vault / 'wiki/new.md', self.vault / 'wiki/hard.md')
        self.page('old.md', 'superseded_by: /hard.md\n')
        self.assertEqual(self.annotations()['replacement']['state'], 'unsafe')
        (self.vault / 'wiki/hard.md').unlink()
        for i in range(self.lifecycle.MAX_REPLACEMENTS + 1):
            self.page(f'chain{i}.md', f'superseded_by: /chain{i+1}.md\n')
        self.page('old.md', 'superseded_by: /chain0.md\n')
        self.assertEqual(self.annotations()['replacement']['state'], 'cap')

    def test_metadata_caps_keep_verified_refs(self):
        import hashlib
        old = self.page('old.md', 'status: deprecated\nsuperseded_by: /big.md\n')
        self.page('big.md', text='x' * (self.lifecycle.MAX_FILE_BYTES + 1))
        source = old.read_text()
        ref = self.cli.read_reference(self.vault, 'wiki/old.md', 'current', 0, 1, source)
        self.assertEqual(ref['readRef']['expectedHash'], hashlib.sha256(old.read_bytes()).hexdigest())
        self.assertEqual(ref['lifecycle']['replacement']['state'], 'cap')
        self.assertNotIn('target', ref['lifecycle']['replacement'])
        self.cli.INDEX_MODULE.build(self.vault)
        selected = next(x for x in self.cli.search(self.vault, 'needle', 10, hybrid=False)['results'] if x['path'] == 'wiki/old.md')
        self.assertEqual(selected['lifecycle']['replacement']['state'], 'cap')
        self.assertEqual(selected['readRef']['expectedHash'], hashlib.sha256(old.read_bytes()).hexdigest())
        self.assertGreater(len(self.lifecycle.reads.read_snapshot(self.vault, 'wiki/big.md')[0]), self.lifecycle.MAX_FILE_BYTES)

        for i in range(250):
            (self.vault / 'wiki' / f'filler-{i}.md').write_text('unrelated')
        budget = self.lifecycle.Budget()
        budget.entries_left = 50
        ref = self.cli.read_reference(self.vault, 'wiki/old.md', 'current', 0, 1, source, metadata_budget=budget)
        self.assertEqual(ref['readRef']['expectedHash'], hashlib.sha256(old.read_bytes()).hexdigest())
        self.assertEqual(ref['lifecycle']['replacement']['state'], 'cap')

        huge = self.page('huge.md', 'status: draft\ncomment: ' + 'x' * self.lifecycle.MAX_FRONTMATTER_CHARS + '\n')
        source = huge.read_text()
        ref = self.cli.read_reference(self.vault, 'wiki/huge.md', 'current', 0, 1, source)
        self.assertIn('readRef', ref)
        self.assertNotIn('lifecycle', ref)

    def test_bounded_snapshot_handles_short_reads_at_exact_budget(self):
        page = self.page('short.md', 'status: draft\n')
        reads = self.lifecycle.reads
        budget = self.lifecycle.Budget()
        budget.bytes_left = page.stat().st_size
        original_read = os.read
        with patch.object(reads.os, 'read', side_effect=lambda fd, size: original_read(fd, min(size, 7))):
            raw, _ = reads.read_snapshot(self.vault, 'wiki/short.md', budget=budget)
        self.assertEqual(raw, page.read_bytes())
        self.assertEqual(budget.bytes_left, 0)

    def test_version_read_once_and_large_index_is_unknown(self):
        for name in ('one.md', 'two.md'):
            self.page(name, 'status: draft\nstale_after: 2000-01-01\n', text='versionneedle')
        index = self.vault / 'wiki/index.md'
        self.cli.INDEX_MODULE.build(self.vault)
        for contents, expected in [(None, 'stale'), ('---\nokf_version: "0.2"\n---\n', 'stale'),
                                   ('---\nokf_version: "0.3"\n---\n' + 'x' * self.lifecycle.MAX_FILE_BYTES, 'unknown')]:
            if contents is None:
                index.unlink(missing_ok=True)
            else:
                index.write_text(contents)
            with self.subTest(contents=contents and contents[:30]), patch.object(self.lifecycle, '_lookup', wraps=self.lifecycle._lookup) as lookup:
                results = self.cli.search(self.vault, 'versionneedle', 10, hybrid=False)['results']
                self.assertEqual(len(results), 2)
                self.assertTrue(all(x['lifecycle']['staleAfter']['state'] == expected for x in results))
                self.assertTrue(all('readRef' in x for x in results))
                self.assertEqual(sum(call.args[1] == 'index.md' for call in lookup.call_args_list), 1)

    def test_surrogate_declarations_keep_ranked_refs_in_cli_and_bridge(self):
        import hashlib
        for name, declaration in (
                ('status', 'status: "\\uD800"\n'),
                ('stale', 'stale_after: "\\uDFFF"\n'),
                ('replacement', 'superseded_by: "https://example.test/\\uD800"\n')):
            self.page(name + '.md', declaration, text='surrogateneedle evidence ' * 3)
        self.page('valid.md', 'status: "café 😀"\n', text='surrogateneedle evidence')
        self.cli.INDEX_MODULE.build(self.vault)
        command = [sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'),
                   'search', 'surrogateneedle', '--vault', str(self.vault), '--no-hybrid']
        human = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertIn('wiki/status.md', human.stdout)
        output = json.loads(subprocess.run(command + ['--json'], capture_output=True, text=True, check=True).stdout)
        results = output['results']
        self.assertEqual(len(results), 4)
        with patch.object(self.lifecycle, 'declarations', return_value={}):
            baseline = self.cli.search(self.vault, 'surrogateneedle', 10, hybrid=False)['results']
        self.assertEqual([{k: v for k, v in item.items() if k != 'lifecycle'} for item in results], baseline)
        for item in results:
            source = (self.vault / item['path']).read_bytes()
            self.assertEqual(item['readRef']['expectedHash'], hashlib.sha256(source).hexdigest())
            if item['path'] == 'wiki/valid.md':
                self.assertEqual(item['lifecycle']['status'], 'café 😀')
            else:
                self.assertNotIn('lifecycle', item)
        bridge = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'),
                                 '--pi-tool', 'search', json.dumps({'query': 'surrogateneedle',
                                 'vault': str(self.vault), 'hybrid': False})],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(bridge.stdout)['payload']['results'], results)

    def test_search_snapshot_history_human_and_bridge(self):
        import hashlib
        self.page('old.md', 'status: deprecated\nstale_after: 2000-01-01\nsuperseded_by: /new.md\n')
        self.page('new.md', 'status: draft\n')
        self.cli.INDEX_MODULE.build(self.vault)
        for query in ('needle', 'needle 2026-01-01'):
            response = self.cli.search(self.vault, query, 10, hybrid=False)
            item = next(x for x in response['results'] if x['path'] == 'wiki/old.md')
            self.assertEqual(item['sourceHash'], hashlib.sha256((self.vault / 'wiki/old.md').read_bytes()).hexdigest())
            self.assertEqual(item['lifecycle']['status'], 'deprecated')
            self.assertEqual(item['lifecycle']['replacement']['state'], 'resolved')
            self.assertEqual(item['readRef']['view'], 'raw' if '2026' in query else 'current')
        self.page('old.md', 'status: draft\nstale_after: 2000-01-01\nsuperseded_by: /new.md\n')
        historical = self.cli.search(self.vault, 'needle 2026-01-01', 10, hybrid=False)
        old = next(x for x in historical['results'] if x['path'] == 'wiki/old.md')
        self.assertEqual(old['lifecycle']['status'], 'draft')
        self.assertEqual(historical['freshness'], 'stale')
        self.assertEqual(old['readRef']['view'], 'raw')
        self.page('old.md', 'status: deprecated\nstale_after: 2000-01-01\nsuperseded_by: /new.md\n')
        self.cli.INDEX_MODULE.build(self.vault)
        self.assertEqual(self.cli.read_reference(self.vault, 'wiki/old.md', 'current', 0, 1, 'different snapshot'), {})
        source = (self.vault / 'wiki/old.md').read_text()
        with patch.object(self.cli.READS_MODULE, 'read_snapshot', side_effect=ValueError('unsafe')):
            self.assertEqual(self.cli.read_reference(self.vault, 'wiki/old.md', 'current', 0, 1, source), {})
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'search', 'needle', '--vault', str(self.vault)], capture_output=True, text=True, check=True)
        self.assertIn('status="deprecated"', result.stdout)
        self.assertIn('superseded_by="/new.md" (resolved)', result.stdout)
        result = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'), '--pi-tool', 'search', json.dumps({'query': 'needle', 'vault': str(self.vault), 'hybrid': False})], capture_output=True, text=True, check=True)
        bridged = json.loads(result.stdout)
        self.assertEqual(bridged['payload']['results'], self.cli.search(self.vault, 'needle', 10, hybrid=False)['results'])

if __name__ == "__main__":
    unittest.main()
