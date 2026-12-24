"""Service-free evaluation contracts; synthetic labels are not live quality evidence."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from module_loading import load_source
E = load_source("test_evaluation", os.environ.get("OSB_EVALUATOR_PATH") or str(Path(__file__).resolve().parents[1] / "scripts/evaluate-retrieval.py"))


class EvaluationTests(unittest.TestCase):
    def test_a04_synthetic_checkpoint_baseline(self):
        """Replay isolated synthetic snapshots against unchanged production retrieval."""
        reports = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing-config.json")}, clear=False))
            for checkpoint in (1, 2):
                vault = root / str(checkpoint)
                (vault / "wiki").mkdir(parents=True)
                for i in range(30):
                    (vault / f"wiki/filler-{i:02}.md").write_text(f"# Background {i}\nCommon unrelated notes.\n")
                old_body = "# Zinnia archive\n\nZinnia quota zinnia quota zinnia quota was 10.\n"
                current_body = ("# Zinnia current\n\nZinnia quota is 20.\n" if checkpoint == 2
                                else "# Zinnia current\n\nZinnia quota is 10.\n")
                correction_body = ("# Cobalt deadline\n\nCobalt deadline is Friday.\n" if checkpoint == 1 else
                                   "# Cobalt deadline\n\nCobalt deadline was Friday. Correction: cobalt deadline is Monday.\n")
                history_body = "# Lupin duration\n\n~~Lupin duration was 90 days.~~\nLupin duration is 30 days.\n"
                bodies = {"wiki/archive.md": old_body, "wiki/current.md": current_body,
                          "wiki/correction.md": correction_body, "wiki/history.md": history_body}
                stable = "---\ntype: concept\nstatus: stable\n---\n"
                deprecated = "---\ntype: concept\nstatus: deprecated\nsuperseded_by: /current.md\n---\n"
                pages = {path: (deprecated if path == "wiki/archive.md" and checkpoint == 2 else stable) + body
                         for path, body in bodies.items()}
                for path, source in pages.items():
                    (vault / path).write_text(source)
                old_metadata = yaml.safe_load(pages["wiki/archive.md"].split("---", 2)[1])
                new_metadata = yaml.safe_load(pages["wiki/current.md"].split("---", 2)[1])
                self.assertEqual(new_metadata, {"type": "concept", "status": "stable"})
                self.assertEqual(old_metadata, ({"type": "concept", "status": "deprecated", "superseded_by": "/current.md"}
                                                if checkpoint == 2 else {"type": "concept", "status": "stable"}))
                if checkpoint == 2:
                    self.assertTrue((vault / "wiki" / old_metadata["superseded_by"].lstrip("/")).is_file())
                E.CLI.INDEX_MODULE.build(vault)
                def target(path, label):
                    source, body = pages[path], bodies[path]
                    text = body.split("\n\n", 1)[1]
                    start = len(source) - len(text)
                    return {"path": path, "hash": E.digest(source.encode()), "evidence": [
                        {"start": start, "end": len(source), "text": text,
                         "label": label, "supportsAnswer": label in {"current", "mixed"}}]}
                history = pages["wiki/history.md"]
                history_target = target("wiki/history.md", "mixed")
                history_start = history.index("~~")
                history_end = history.index("\n", history_start) + 1
                history_target["evidence"] = [
                    {"start": history_start, "end": history_end, "text": history[history_start:history_end],
                     "label": "stale", "supportsAnswer": True},
                    {"start": history_end, "end": len(history), "text": history[history_end:],
                     "label": "current", "supportsAnswer": False}]
                cases = [
                    {"id": "replacement", "category": "replacement", "intent": "current",
                     "split": "development", "queries": {"en": "zinnia quota", "it": "zinnia quota"},
                     "targets": [target("wiki/archive.md", "stale" if checkpoint == 2 else "current"),
                                 target("wiki/current.md", "current")]},
                    {"id": "correction", "category": "correction", "intent": "current",
                     "split": "development", "queries": {"en": "cobalt deadline", "it": "cobalt deadline"},
                     "targets": [target("wiki/correction.md", "mixed" if checkpoint == 2 else "current")]},
                    {"id": "history", "category": "history", "intent": "historical",
                     "split": "development", "queries": {"en": "lupin duration 2025-01-01", "it": "lupin duration 2025-01-01"},
                     "targets": [history_target]},
                ]
                gold = {"version": 1, "revision": f"synthetic-checkpoint-{checkpoint}", "intents": cases}
                before = {p.relative_to(vault): p.read_bytes() for p in vault.rglob("*") if p.is_file()}
                report = E.evaluate(vault, gold)
                again = E.evaluate(vault, gold)
                self.assertEqual([r["methods"] for r in report["queries"]], [r["methods"] for r in again["queries"]])
                recall_cases = [
                    {"id": "relevant", "query": "zinnia quota", "acceptablePages": (["wiki/archive.md", "wiki/current.md"] if checkpoint == 1 else ["wiki/current.md"])},
                    {"id": "negative-match", "query": "cobalt bicycle repair", "acceptablePages": []},
                    {"id": "negative-none", "query": "unfindablexylophone", "acceptablePages": []}]
                recall = E.recall_metrics(vault, recall_cases)
                self.assertEqual(recall, E.recall_metrics(vault, recall_cases))
                evidence = {row["id"]: row["methods"]["bm25"]["evidence"] for row in report["queries"] if row["language"] == "en"}
                result = {"checkpoint": checkpoint, "recall": recall["summary"],
                          "replacementLabels": evidence["replacement"]["exposedLabels"],
                          "staleBeforeCurrent": evidence["replacement"]["staleBeforeCurrent"],
                          "correctionLabels": evidence["correction"]["exposedLabels"],
                          "correctionAnswerHit": evidence["correction"]["answerHit"],
                          "historicalLabels": evidence["history"]["exposedLabels"],
                          "historicalAnswerHit": evidence["history"]["answerHit"]}
                reports.append(result)
                self.assertEqual(recall["summary"], {
                    "expected": 3, "failed": 0, "falsePositive": 0, "negativeJudged": 2,
                    "negativeSilence": 2, "positiveJudged": 1, "positiveSilence": 0,
                    "relevantHit": 1, "wrongPageInjection": 0})
                self.assertEqual(before, {p.relative_to(vault): p.read_bytes() for p in vault.rglob("*") if p.is_file()})
                # Failed search cannot be classified as a silent negative.
                with patch.object(E.CLI, "search", side_effect=RuntimeError("fixture failure")):
                    failure = E.recall_metrics(vault, [recall_cases[-1]])
                self.assertEqual(failure["summary"]["failed"], 1)
                self.assertEqual(failure["summary"]["negativeJudged"], 0)
                self.assertIsNone(failure["cases"][0]["silence"])
                with patch.object(E.RECALL, "format_recall", side_effect=RuntimeError("fixture format failure")):
                    failure = E.recall_metrics(vault, [recall_cases[-1]])
                self.assertEqual(failure["summary"]["failed"], 1)
                self.assertIsNone(failure["cases"][0]["falsePositive"])
            if os.environ.get("A04_REPORT") == "1":
                print("A04_BASELINE=" + json.dumps(reports, sort_keys=True))

    def test_a03b_archive_recall_comparison(self):
        """Independent labeled archive fixture; compare the old policy and actual selection."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / 'vault'
            wiki = vault / 'wiki'
            wiki.mkdir(parents=True)
            for i in range(30):
                (wiki / f'filler-{i}.md').write_text('# Background\n\nUnrelated text.\n')
            (wiki / 'archive.md').write_text('---\ntype: concept\nstatus: stable\nx-osb-recall-role: archive\n---\n\nZinnia quota zinnia quota zinnia quota was 10.\n')
            (wiki / 'current.md').write_text('---\ntype: concept\nstatus: stable\n---\n\nZinnia quota is 20.\n')
            E.CLI.INDEX_MODULE.build(vault)
            before = {p.relative_to(vault): p.read_bytes() for p in vault.rglob('*') if p.is_file()}
            cases = [{'id': 'current', 'query': 'zinnia quota', 'acceptablePages': ['wiki/current.md']},
                     {'id': 'negative', 'query': 'zinnia bicycle repair', 'acceptablePages': []}]
            baseline_path = os.environ.get('OSB_A03B_BASELINE_RECALL')
            if baseline_path:
                baseline = load_source('a03b_baseline_recall', baseline_path)
                with patch.object(E, 'RECALL', baseline):
                    old = E.recall_metrics(vault, cases, max_results=1)
                    old_order = E.recall_metrics(vault, cases[:1], max_results=2)['cases'][0]['pages']
            else:
                # Identical A03a ordering on this fixture, without requiring Git in tests.
                with patch.object(E.RECALL, '_prefer_non_archive', side_effect=lambda items, historical: items):
                    old = E.recall_metrics(vault, cases, max_results=1)
                    old_order = E.recall_metrics(vault, cases[:1], max_results=2)['cases'][0]['pages']
            new = E.recall_metrics(vault, cases, max_results=1)
            new_order = E.recall_metrics(vault, cases[:1], max_results=2)['cases'][0]['pages']
            self.assertEqual(old_order, ['wiki/archive.md', 'wiki/current.md'])
            self.assertEqual(new_order, ['wiki/current.md', 'wiki/archive.md'])
            self.assertEqual((old['summary']['relevantHit'], new['summary']['relevantHit']), (0, 1))
            for report in (old, new):
                self.assertEqual(report['summary']['failed'], 0)
                self.assertEqual(report['summary']['negativeSilence'], 1)
                self.assertEqual(report['summary']['positiveSilence'], 0)
            self.assertEqual(before, {p.relative_to(vault): p.read_bytes() for p in vault.rglob('*') if p.is_file()})
            if os.environ.get('A03B_REPORT') == '1':
                print('A03B_COMPARISON=' + json.dumps({'baseline': old['summary'], 'baselineOrder': old_order,
                                                       'candidate': new['summary'], 'candidateOrder': new_order}, sort_keys=True))

    def test_a03a_recall_evidence_probes(self):
        """Fixed synthetic judgments; compare the actual runtime on both revisions."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            for i in range(30):
                (wiki / f"filler-{i}.md").write_text(f"# Background {i}\nCommon unrelated notes.\n")
            for name, body in {
                "current.md": "# Zinnia quota\n\nZinnia quota is twenty.\n",
                "correction.md": "# Cobalt deadline\n\nCobalt deadline is Monday.\n",
                "orchid.md": "# Orchid\n\nOrchid is a project.\n",
            }.items():
                (wiki / name).write_text("---\ntype: note\nstatus: stable\n---\n" + body)
            E.CLI.INDEX_MODULE.build(vault)
            cases = [
                {"id": "relevant", "query": "zinnia quota", "acceptablePages": ["wiki/current.md"]},
                {"id": "irrelevant-shared", "query": "cobalt bicycle repair", "acceptablePages": []},
                {"id": "irrelevant-none", "query": "unfindablexylophone", "acceptablePages": []},
                {"id": "mixed", "query": "zinnia quota plus cobalt bicycle repair", "acceptablePages": ["wiki/current.md"]},
                {"id": "single-path", "query": "orchid", "acceptablePages": ["wiki/orchid.md"]},
                {"id": "single-content", "query": "cobalt", "acceptablePages": ["wiki/correction.md"]},
                {"id": "historical", "query": "zinnia quota 2025-01-01", "acceptablePages": ["wiki/current.md"]},
            ]
            before = {p.relative_to(vault): p.read_bytes() for p in vault.rglob("*") if p.is_file()}
            report = E.recall_metrics(vault, cases)
            self.assertEqual(report, E.recall_metrics(vault, cases))
            self.assertEqual(report["summary"]["failed"], 0)
            rows = {row["id"]: row for row in report["cases"]}
            self.assertTrue(rows["irrelevant-shared"]["silence"])
            self.assertEqual(rows["mixed"]["pages"], ["wiki/current.md"])
            self.assertTrue(rows["relevant"]["relevantHit"])
            self.assertTrue(rows["single-path"]["relevantHit"])
            self.assertTrue(rows["single-content"]["relevantHit"])
            self.assertTrue(rows["historical"]["relevantHit"])
            self.assertEqual(before, {p.relative_to(vault): p.read_bytes() for p in vault.rglob("*") if p.is_file()})
            if os.environ.get("A03A_REPORT") == "1":
                print("A03A_PROBES=" + json.dumps(report, sort_keys=True))

    def test_recall_metrics_replacement_in_and_out_of_lexical_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            (vault / "wiki").mkdir(parents=True)
            for i in range(40):
                (vault / f"wiki/filler-{i}.md").write_text("# Background\nCommon notes.\n")
            (vault / "wiki/old.md").write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: /new.md\n---\n\nzinnia quota zinnia quota.\n")
            target = vault / "wiki/new.md"
            for body in ("independent current evidence", "zinnia quota current evidence"):
                with self.subTest(body=body):
                    target.write_text("---\ntype: note\nstatus: stable\n---\n\n" + body + ".\n")
                    E.CLI.INDEX_MODULE.build(vault)
                    result = E.recall_metrics(vault, [{"id": "replacement", "query": "zinnia quota",
                                                     "acceptablePages": ["wiki/new.md"]}], max_results=1)
                    self.assertEqual(result['summary']['failed'], 0)
                    self.assertEqual(result['cases'][0]['pages'], ['wiki/new.md'])
                    self.assertTrue(result['cases'][0]['relevantHit'])
                    self.assertFalse(result['cases'][0]['wrongPageInjection'])

    def test_incomplete_replacement_empty_vs_delivered_fallback_and_policy_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            for i in range(40):
                (wiki / f"filler-{i}.md").write_text("# Background\nCommon notes.\n")
            old = wiki / "old.md"
            old.write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: /new.md\n---\n\nzinnia quota zinnia quota.\n")
            (wiki / "new.md").write_text("---\ntype: note\nstatus: stable\n---\n\nindependent replacement.\n")
            case = [{"id": "negative", "query": "zinnia quota", "acceptablePages": []}]
            E.CLI.INDEX_MODULE.build(vault)
            for failure in (RuntimeError("fixture"), E.RECALL.RecallTimeout()):
                with self.subTest(failure=type(failure).__name__), patch.object(E.CLI, "recall_terminal_item", side_effect=failure):
                    result = E.recall_metrics(vault, case)
                self.assertEqual(result['summary']['failed'], 1)
                self.assertIsNone(result['cases'][0]['silence'])
            with patch.object(E.RECALL, "HYBRID_RESERVE_SECONDS", 100):
                result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 1)
            self.assertIsNone(result['cases'][0]['silence'])
            (wiki / "current.md").write_text("---\ntype: note\nstatus: stable\n---\n\nzinnia quota evidence.\n")
            E.CLI.INDEX_MODULE.build(vault)
            with patch.object(E.CLI, "recall_terminal_item", side_effect=RuntimeError("fixture")):
                result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 0)
            self.assertEqual(result['cases'][0]['pages'], ['wiki/current.md'])
            (wiki / "current.md").unlink()
            (wiki / "new.md").unlink()
            E.CLI.INDEX_MODULE.build(vault)
            result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 0)
            self.assertTrue(result['cases'][0]['silence'])

    def test_terminal_version_cap_is_incomplete_not_policy_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            for i in range(40):
                (wiki / f"filler-{i}.md").write_text("# Background\nCommon notes.\n")
            (wiki / "old.md").write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: /new.md\n---\n\nzinnia quota zinnia quota.\n")
            terminal = wiki / "new.md"
            index = wiki / "index.md"
            case = [{"id": "negative", "query": "zinnia quota", "acceptablePages": []}]
            for value in ("", "2999-01-01"):
                with self.subTest(stale_after=value):
                    terminal.write_text(f"---\ntype: note\nstatus: stable\nstale_after: {value}\n---\n\nindependent.\n")
                    index.write_text('---\nokf_version: "0.3"\n---\n' + 'x' * (E.CLI.search_lifecycle.MAX_FILE_BYTES + 1))
                    E.CLI.INDEX_MODULE.build(vault)
                    result = E.recall_metrics(vault, case)
                    self.assertEqual(result['summary']['failed'], 1)
                    self.assertEqual(result['summary']['negativeJudged'], 0)
                    self.assertIsNone(result['cases'][0]['silence'])
                    # A delivered lexical fallback stays usable on optional cap.
                    current = wiki / "current.md"
                    current.write_text("---\ntype: note\nstatus: stable\n---\n\nzinnia quota evidence.\n")
                    E.CLI.INDEX_MODULE.build(vault)
                    result = E.recall_metrics(vault, case)
                    self.assertEqual(result['summary']['failed'], 0)
                    self.assertEqual(result['cases'][0]['pages'], ['wiki/current.md'])
                    current.unlink()
                    # Invalid version remains a completed conservative rejection.
                    index.write_text('---\nokf_version: "invalid"\n---\n')
                    E.CLI.INDEX_MODULE.build(vault)
                    result = E.recall_metrics(vault, case)
                    self.assertEqual(result['summary']['failed'], 0)
                    self.assertTrue(result['cases'][0]['silence'])
                    # A readable v0.3 index admits the fresh terminal.
                    index.write_text('---\nokf_version: "0.3"\n---\n')
                    E.CLI.INDEX_MODULE.build(vault)
                    positive = [{"id": "positive", "query": "zinnia quota", "acceptablePages": ['wiki/new.md']}]
                    result = E.recall_metrics(vault, positive)
                    self.assertEqual(result['summary']['failed'], 0)
                    self.assertTrue(result['cases'][0]['relevantHit'])

    def test_terminal_version_unavailable_is_incomplete_not_policy_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            for i in range(40):
                (wiki / f"filler-{i}.md").write_text("# Background\nCommon notes.\n")
            (wiki / "old.md").write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: /new.md\n---\n\nzinnia quota zinnia quota.\n")
            (wiki / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
            terminal = wiki / "new.md"
            case = [{"id": "negative", "query": "zinnia quota", "acceptablePages": []}]
            lifecycle = E.CLI.search_lifecycle
            read_snapshot, matches = lifecycle.reads.read_snapshot, lifecycle._matches
            def unreadable(vault, page, *args, **kwargs):
                if page == 'wiki/index.md':
                    raise PermissionError("fixture denied root version read")
                return read_snapshot(vault, page, *args, **kwargs)
            def ambiguous(fd, name, budget):
                if name == 'index.md':
                    return ['index.md', 'INDEX.md']
                return matches(fd, name, budget)
            for value in ('', '2999-01-01'):
                for failure in ('permission', 'ambiguous'):
                    with self.subTest(stale_after=value, failure=failure):
                        terminal.write_text(f"---\ntype: note\nstatus: stable\nstale_after: {value}\n---\n\nindependent.\n")
                        E.CLI.INDEX_MODULE.build(vault)
                        target, name, side_effect = ((lifecycle.reads, 'read_snapshot', unreadable) if failure == 'permission'
                                                     else (lifecycle, '_matches', ambiguous))
                        with patch.object(target, name, side_effect=side_effect):
                            result = E.recall_metrics(vault, case)
                        self.assertEqual(result['summary']['failed'], 1)
                        self.assertEqual(result['summary']['negativeJudged'], 0)
                        self.assertIsNone(result['cases'][0]['silence'])
                        current = wiki / 'current.md'
                        current.write_text("---\ntype: note\nstatus: stable\n---\n\nzinnia quota evidence.\n")
                        E.CLI.INDEX_MODULE.build(vault)
                        with patch.object(target, name, side_effect=side_effect):
                            result = E.recall_metrics(vault, case)
                        self.assertEqual(result['summary']['failed'], 0)
                        self.assertEqual(result['cases'][0]['pages'], ['wiki/current.md'])
                        current.unlink()

    def test_hop_cap_incomplete_and_completed_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(patch.dict(os.environ, {"HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
                                                     "OBSIDIAN_AGENT_CONFIG": str(root / "missing.json")}, clear=False))
            vault = root / "vault"
            wiki = vault / "wiki"
            wiki.mkdir(parents=True)
            for i in range(40):
                (wiki / f"filler-{i}.md").write_text("# Background\nCommon notes.\n")
            cap = E.CLI.search_lifecycle.MAX_REPLACEMENTS
            for i in range(cap + 1):
                (wiki / f"chain-{i}.md").write_text(
                    f"---\ntype: note\nstatus: deprecated\nsuperseded_by: /chain-{i + 1}.md\n---\n\n"
                    + ("zinnia quota zinnia quota.\n" if i == 0 else "intermediate.\n"))
            terminal = wiki / f"chain-{cap + 1}.md"
            terminal.write_text("---\ntype: note\nstatus: stable\n---\n\nterminal.\n")
            case = [{"id": "negative", "query": "zinnia quota", "acceptablePages": []}]
            E.CLI.INDEX_MODULE.build(vault)
            result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 1)
            self.assertEqual(result['summary']['negativeJudged'], 0)
            self.assertIsNone(result['cases'][0]['silence'])
            # A stable terminal at the cap is still promotable.
            last = wiki / f"chain-{cap}.md"
            saved = last.read_text()
            last.write_text("---\ntype: note\nstatus: stable\n---\n\nterminal.\n")
            E.CLI.INDEX_MODULE.build(vault)
            positive = [{"id": "positive", "query": "zinnia quota", "acceptablePages": [f"wiki/chain-{cap}.md"]}]
            result = E.recall_metrics(vault, positive)
            self.assertEqual(result['summary']['failed'], 0)
            self.assertTrue(result['cases'][0]['relevantHit'])
            last.write_text(saved)
            # Missing and syntactically ineligible links are completed rejections,
            # even at the boundary, rather than incomplete traversal.
            terminal.unlink()
            E.CLI.INDEX_MODULE.build(vault)
            result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 0)
            self.assertTrue(result['cases'][0]['silence'])
            last.write_text("---\ntype: note\nstatus: deprecated\nsuperseded_by: https://example.test/no.md\n---\n\nintermediate.\n")
            E.CLI.INDEX_MODULE.build(vault)
            result = E.recall_metrics(vault, case)
            self.assertEqual(result['summary']['failed'], 0)
            self.assertTrue(result['cases'][0]['silence'])

    def test_recall_metrics_exact_counts_and_failure(self):
        item = {"path": "wiki/example.md", "score": 3, "lineStart": 1, "lineEnd": 1,
                "excerpt": "Synthetic excerpt.", "readRef": {"page": "wiki/example.md"}}
        def search(vault, query, *args, **kwargs):
            kwargs.get("_recall_assessments", {})[("wiki/example.md", None)] = {"status": None, "hasStaleAfter": False}
            if query == "failure":
                raise RuntimeError("failed search")
            return {"freshness": "current-by-hash", "fallback": "bm25", "results": [] if query == "none" else [item]}
        cases = [{"id": "hit", "query": "synthetic excerpt", "acceptablePages": ["wiki/example.md"]},
                 {"id": "miss", "query": "none", "acceptablePages": ["wiki/example.md"]},
                 {"id": "false", "query": "synthetic excerpt", "acceptablePages": []},
                 {"id": "silent", "query": "none", "acceptablePages": []},
                 {"id": "failed", "query": "failure", "acceptablePages": []}]
        with patch.object(E.CLI, "search", side_effect=search):
            result = E.recall_metrics(Path("."), cases)
        self.assertEqual(result["summary"], {"expected": 5, "failed": 1, "negativeJudged": 2,
            "falsePositive": 1, "negativeSilence": 1, "positiveJudged": 2, "relevantHit": 1,
            "positiveSilence": 1, "wrongPageInjection": 1})
        self.assertIsNone(result["cases"][-1]["silence"])
        self.assertIsNone(result["cases"][-1]["falsePositive"])

    def test_recall_measurement_accepts_runtime_selected_subset_and_rejects_mismatch(self):
        def item(path):
            return {"path": path, "score": 3, "lineStart": 1, "lineEnd": 1,
                    "excerpt": "Synthetic excerpt.", "readRef": {"page": path}}
        results = [item("wiki/omitted.md"), item("wiki/selected.md")]
        response = {"freshness": "current-by-hash", "fallback": "bm25", "results": results}
        cases = [{"id": "selected", "query": "synthetic", "acceptablePages": ["wiki/selected.md"]}]

        def selected_recall(vault, query, max_results, token_budget, **kwargs):
            found = E.RECALL.load_source("fixture", "unused").search(vault, query, max_results)
            kwargs["outcome"]["status"] = "completed"
            return E.RECALL.format_recall(found["results"][1:], token_budget)

        with patch.object(E.CLI, "search", return_value=response), \
             patch.object(E.RECALL, "recall", side_effect=selected_recall):
            result = E.recall_metrics(Path("."), cases)
        self.assertEqual(result["cases"][0]["pages"], ["wiki/selected.md"])
        self.assertEqual(result["summary"]["relevantHit"], 1)
        self.assertEqual(result["summary"]["wrongPageInjection"], 0)
        self.assertEqual(result["summary"]["failed"], 0)

        def mismatched_recall(*args, **kwargs):
            selected_recall(*args, **kwargs)
            return None

        with patch.object(E.CLI, "search", return_value=response), \
             patch.object(E.RECALL, "recall", side_effect=mismatched_recall):
            result = E.recall_metrics(Path("."), cases)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertIsNone(result["cases"][0]["silence"])

    def test_recall_assessment_failure_is_not_silence(self):
        item = {"path": "wiki/example.md", "score": 3, "lineStart": 1, "lineEnd": 1,
                "excerpt": "Synthetic excerpt.", "readRef": {"page": "wiki/example.md", "expectedHash": "a" * 64}}
        response = {"freshness": "current-by-hash", "fallback": "bm25", "results": [item]}
        cases = [{"id": "negative", "query": "synthetic excerpt", "acceptablePages": []}]
        with patch.object(E.CLI, "search", return_value=response):
            result = E.recall_metrics(Path("."), cases)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertIsNone(result["cases"][0]["silence"])

        def deprecated(*args, **kwargs):
            kwargs["_recall_assessments"][("wiki/example.md", "a" * 64)] = {"status": "deprecated", "hasStaleAfter": False}
            return response
        with patch.object(E.CLI, "search", side_effect=deprecated):
            result = E.recall_metrics(Path("."), cases)
        self.assertEqual(result["summary"]["failed"], 0)
        self.assertEqual(result["summary"]["negativeSilence"], 1)

    def test_exact_metrics_and_cutoff(self):
        results = [{"path": page} for page in ["wiki/x.md", "wiki/a.md", "wiki/b.md"]]
        score = E.page_metrics(results, ["wiki/a.md", "wiki/b.md"], [1, 2], 2)
        self.assertEqual(score, {"hit@1": 0, "recall@1": 0, "hit@2": 1, "recall@2": .5, "mrr@2": .5})
        self.assertEqual(E.page_metrics(results, ["wiki/z.md"], [3], 3)["mrr@3"], 0)

    def fixture(self, vault):
        (vault / "wiki").mkdir()
        source = "---\ntype: Note\n---\n# Archive\n\nOld value was 10.\n" + "padding " * 60 + "\nCurrent value is 20.\n"
        (vault / "wiki/archive.md").write_text(source)
        spans = []
        for text, label in [("Old value was 10.", "stale"), ("Current value is 20.", "current")]:
            start = source.index(text)
            spans.append({"start": start, "end": start + len(text), "text": text,
                          "label": label, "supportsAnswer": label == "current"})
        # Review non-factual surrounding context explicitly, not just markers.
        cursor = 0
        for span in list(spans):
            if source[cursor:span["start"]].strip():
                spans.append({"start": cursor, "end": span["start"], "text": source[cursor:span["start"]],
                              "label": "neither", "supportsAnswer": False})
            cursor = span["end"]
        gold = {"version": 1, "revision": "synthetic-v1", "intents": [{"id": "archive", "split": "held-out",
                "category": "current-fact", "intent": "current", "queries": {"en": "Archive value", "it": "Valore archivio"},
                "canonicalPages": ["wiki/archive.md"], "targets": [{"path": "wiki/archive.md",
                "hash": hashlib.sha256(source.encode()).hexdigest(), "evidence": spans}]}]}
        return source, gold

    def test_evaluator_bm25_and_hybrid_lexical_evidence_use_physical_lines(self):
        for separator in ("\u2028", "\f"):
            with self.subTest(separator=repr(separator)), tempfile.TemporaryDirectory() as tmp:
                vault = Path(tmp)
                (vault / "wiki").mkdir()
                source = "Heading" + separator + " context\n\nCurrent timeout is 30 seconds.\n"
                (vault / "wiki/value.md").write_text(source)
                other = "Unrelated semantic content."
                (vault / "wiki/zother.md").write_text(other)
                gold = {"version": 1, "revision": "physical-lines", "intents": [{"id": "value",
                    "split": "held-out", "category": "fact", "intent": "current",
                    "queries": {"en": "current timeout", "it": "current timeout"},
                    "targets": [{"path": "wiki/value.md", "hash": E.digest(source.encode()), "evidence": [
                        {"start": 0, "end": source.index("Current"), "text": source[:source.index("Current")], "label": "neither", "supportsAnswer": False},
                        {"start": source.index("Current"), "end": len(source), "text": source[source.index("Current"):], "label": "current", "supportsAnswer": True}]}]}]}
                E.CLI.INDEX_MODULE.build(vault)
                chunk = {"start": 0, "end": len(other), "source": other, "vector": [1.0]}
                semantic = [("wiki/zother.md", 1.0, 0, chunk)]
                cache = E.cache_provenance(vault)
                cache["chunks.json"] = {"settings": {}}
                with patch.object(E, "cache_provenance", return_value=cache), \
                     patch.object(E, "model_metadata", return_value={}), \
                     patch.object(E.CHUNKS, "model_digest", return_value="fixture"), \
                     patch.object(E.CHUNKS, "embeddings", return_value=[[1.0]]), \
                     patch.object(E.R, "_valid_semantic_pages", return_value=(None, {"wiki/zother.md": [chunk]})), \
                     patch.object(E.R, "score_semantic_pages", return_value=semantic):
                    report = E.evaluate(vault, gold, live=True, model="fixture")
                for row in report["queries"]:
                    bm25, hybrid = row["methods"]["bm25"], row["methods"]["rrf"]
                    index = next(i for i, result in enumerate(hybrid["results"]) if result["path"] == "wiki/value.md")
                    self.assertEqual(hybrid["results"][index]["match"], "bm25")
                    self.assertEqual(bm25["results"][0]["excerpt"], hybrid["results"][index]["excerpt"])
                    self.assertEqual(bm25["evidence"]["ku@1"], 1)
                    self.assertEqual(hybrid["evidence"]["exposedLabels"][index], "current")
                    self.assertEqual(hybrid["evidence"]["answerHit"], 1)
                    result = dict(bm25["results"][0])
                    line_start, line_end = result["lineStart"], result["lineEnd"]
                    result.update(lineStart=1, lineEnd=1)
                    self.assertEqual(E.evidence_metrics([result], gold["intents"][0], vault)["ku@1"], 1)
                    result.update(lineStart=line_start, lineEnd=line_end, readRef={**result["readRef"], "expectedHash": "invalid"})
                    self.assertEqual(E.evidence_metrics([result], gold["intents"][0], vault)["ku@1"], 1)
                    result.pop("readRef")
                    self.assertEqual(E.evidence_metrics([result], gold["intents"][0], vault)["ku@1"], 1)

    def test_shortened_source_refuses_stale_line_span(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            case = gold["intents"][0]
            target = case["targets"][0]
            result = {"path": target["path"], "lineStart": 3, "lineEnd": 3, "excerpt": "---",
                      "readRef": {"page": target["path"], "expectedHash": E.digest(source.encode()),
                                  "view": "current", "start": 15, "end": 19}}
            (vault / target["path"]).write_text("Replacement line.\n")
            with self.assertRaisesRegex(ValueError, "invalid or stale evidence line span"):
                E.evidence_metrics([result], case, vault)

    def test_temporal_full_span_is_not_exposed_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            E.validate_gold(gold, vault)
            target = gold["intents"][0]["targets"][0]
            result = {"path": target["path"], "charStart": 0, "charEnd": len(source),
                      "excerpt": " ".join(source.split())[:359].rstrip() + "…"}
            score = E.evidence_metrics([result], gold["intents"][0], vault)
            self.assertEqual(score["fullSpanLabels"], ["mixed"])
            self.assertEqual(score["exposedLabels"], ["stale"])
            self.assertEqual(score["ku@1"], 0)
            self.assertTrue(score["staleBeforeCurrent"])

    def test_projected_current_evidence_keeps_answer_support_credit_with_trailing_strike(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            source = "The timeout is 30 seconds. ~~90 seconds.~~"
            (vault / "wiki/timeout.md").write_text(source)
            case = {"intent": "current", "queries": {"en": "current timeout", "it": "timeout attuale"},
                    "targets": [{"path": "wiki/timeout.md", "evidence": [{"start": 0,
                    "end": len(source), "text": source, "label": "current", "supportsAnswer": True}]}]}
            result = {"path": "wiki/timeout.md", "charStart": 0, "charEnd": len(source),
                      "excerpt": "The timeout is 30 seconds."}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["current"])
            self.assertEqual(score["ku@1"], 1)
            self.assertEqual(score["answerHit"], 1)

    def test_projected_evidence_with_masked_leading_line_uses_actual_search_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            source = "~~The timeout was 90 seconds.~~\nThe timeout is 30 seconds.\n"
            page = vault / "wiki/timeout.md"
            page.write_text(source)
            E.CLI.INDEX_MODULE.build(vault)
            query = "current timeout"
            result = next(row for row in E.CLI.search(vault.resolve(), query, 10)["results"]
                          if row["path"] == "wiki/timeout.md")
            self.assertEqual(result["excerpt"], "The timeout is 30 seconds.")
            self.assertEqual((result["lineStart"], result["lineEnd"]), (2, 2))
            case = {"intent": "current", "queries": {"en": query, "it": "timeout attuale"},
                    "targets": [{"path": "wiki/timeout.md", "evidence": [{"start": 0,
                    "end": len(source), "text": source, "label": "current", "supportsAnswer": True}]}]}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["current"])
            self.assertEqual(score["ku@1"], 1)
            self.assertEqual(score["answerHit"], 1)

    def test_fully_masked_current_span_does_not_receive_answer_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            source = "~~The timeout was 90 seconds.~~"
            (vault / "wiki/timeout.md").write_text(source)
            case = {"intent": "current", "queries": {"en": "current timeout", "it": "timeout attuale"},
                    "targets": [{"path": "wiki/timeout.md", "evidence": [{"start": 0,
                    "end": len(source), "text": source, "label": "current", "supportsAnswer": True}]}]}
            result = {"path": "wiki/timeout.md", "charStart": 0, "charEnd": len(source), "excerpt": ""}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["unjudgeable"])
            self.assertIsNone(score["ku@1"])
            self.assertIsNone(score["answerHit"])

    def test_historical_evidence_keeps_unprojected_answer_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            source = "~~The timeout was 90 seconds.~~"
            (vault / "wiki/timeout.md").write_text(source)
            case = {"intent": "historical", "queries": {"en": "timeout 2025-02-14", "it": "timeout 2025-02-14"},
                    "targets": [{"path": "wiki/timeout.md", "evidence": [{"start": 0,
                    "end": len(source), "text": source, "label": "stale", "supportsAnswer": True}]}]}
            result = {"path": "wiki/timeout.md", "charStart": 0, "charEnd": len(source), "excerpt": source}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["stale"])
            self.assertEqual(score["answerHit"], 1)

    def test_truncated_current_evidence_does_not_receive_answer_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            source = "The timeout is 30 seconds. All workers use this value."
            (vault / "wiki/timeout.md").write_text(source)
            case = {"intent": "current", "queries": {"en": "current timeout", "it": "timeout attuale"},
                    "targets": [{"path": "wiki/timeout.md", "evidence": [{"start": 0,
                    "end": len(source), "text": source, "label": "current", "supportsAnswer": True}]}]}
            cut = len("The timeout is 30 seconds.")
            result = {"path": "wiki/timeout.md", "charStart": 0, "charEnd": cut,
                      "excerpt": "The timeout is 30 seconds."}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["unjudgeable"])
            self.assertIsNone(score["ku@1"])
            self.assertIsNone(score["answerHit"])

    def test_evaluation_hit_and_recall_depth_is_independent_of_mrr_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            target = gold["intents"][0]["targets"][0]["path"]
            results = [{"path": "wiki/other.md", "score": 2}, {"path": target, "score": 1}]
            response = {"results": results, "fallback": None, "freshness": "current-by-hash"}
            with patch.object(E.CLI, "search", return_value=response):
                report = E.evaluate(vault, gold, cutoff=1)
            metrics = report["queries"][0]["methods"]["bm25"]["metrics"]
            self.assertEqual(metrics["mrr@1"], 0)
            self.assertEqual(metrics["hit@3"], 1)
            self.assertEqual(metrics["recall@3"], 1)
            self.assertEqual(metrics["hit@10"], 1)
            self.assertEqual(metrics["recall@10"], 1)

    def test_repeated_text_beyond_excerpt_is_not_visible_gold_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            source = source.replace("Current value is 20.", "Old value was 10.")
            (vault / "wiki/archive.md").write_text(source)
            case = gold["intents"][0]
            target = case["targets"][0]
            target["hash"] = E.digest(source.encode())
            text = "Old value was 10."
            start = source.rindex(text)
            target["evidence"] = [{"start": start, "end": start + len(text), "text": text,
                                   "label": "current", "supportsAnswer": True}]
            E.validate_gold(gold, vault)
            result = {"path": target["path"], "charStart": 0, "charEnd": len(source),
                      "excerpt": " ".join(source.split())[:359].rstrip() + "…"}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["unjudgeable"])
            self.assertIsNone(score["ku@1"])

    def test_current_substring_does_not_judge_unreviewed_surrounding_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            source = "# Quota\n\nCurrent value is 20.\n\nUnmarked old value 10.\n"
            (vault / "wiki/archive.md").write_text(source)
            case = gold["intents"][0]
            target = case["targets"][0]
            target["hash"] = E.digest(source.encode())
            text = "Current value is 20."
            start = source.index(text)
            target["evidence"] = [{"start": start, "end": start + len(text), "text": text,
                                   "label": "current", "supportsAnswer": True}]
            result = {"path": target["path"], "charStart": 0, "charEnd": len(source),
                      "excerpt": " ".join(source.split())}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["fullSpanLabels"], ["unjudgeable"])
            self.assertEqual(score["exposedLabels"], ["unjudgeable"])
            self.assertIsNone(score["ku@1"])

    def test_unknown_context_cannot_be_overruled_by_mixed_current_substrings(self):
        self.assertEqual(E.combine_labels(["current", "stale", "unjudgeable"]), "unjudgeable")
        self.assertEqual(E.combine_labels(["mixed", "unjudgeable"]), "unjudgeable")

    def test_reviewed_mixed_negated_quoted_and_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            for label in ["mixed", "neither", "unjudgeable"]:
                gold["intents"][0]["targets"][0]["evidence"][0]["label"] = label
                span = gold["intents"][0]["targets"][0]["evidence"][0]
                result = {"path": "wiki/archive.md", "charStart": span["start"], "charEnd": span["end"],
                          "excerpt": "Old value was 10."}
                score = E.evidence_metrics([result], gold["intents"][0], vault)
                self.assertEqual(score["exposedLabels"], [label])
                self.assertEqual(score["ku@1"], None if label == "unjudgeable" else 0)

    def test_reviewed_mixed_history_is_useful_not_automatically_a_contradiction(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            case = gold["intents"][0]
            spans = case["targets"][0]["evidence"]
            spans[0]["label"] = "mixed"
            spans[0]["supportsAnswer"] = True
            result = {"path": "wiki/archive.md", "charStart": spans[0]["start"], "charEnd": spans[0]["end"],
                      "excerpt": spans[0]["text"]}
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["exposedLabels"], ["mixed"])
            self.assertEqual(score["ku@1"], 1, "credit requires a whole-span reviewed answer judgment")
            self.assertFalse(score["staleBeforeCurrent"])
            self.assertTrue(score["mixedBeforeCurrent"])

    def test_model_report_pairing_rejects_drift_and_degradation(self):
        import copy
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            baseline = E.evaluate(vault, gold)
            baseline["provenance"]["modelDigest"] = "synthetic-baseline"
            baseline["provenance"]["caches"]["chunks.json"] = {"embeddingInputScheme": "fixture", "settings": {"maxChars": 100}}
            for row in baseline["queries"]:
                row["semanticStatus"] = "complete"
                row["methods"]["rrf"] = copy.deepcopy(row["methods"]["bm25"])
            candidate = copy.deepcopy(baseline)
            candidate["provenance"]["modelDigest"] = "synthetic-candidate"
            candidate["queries"][0]["methods"]["rrf"]["metrics"]["mrr@10"] = .5
            compared = E.compare_reports(baseline, candidate)
            self.assertEqual(compared["paired"]["en"]["mean"], -.5)
            self.assertEqual(compared["paired"]["paired-intents"]["intents"], 1)
            candidate["queries"][0]["semanticStatus"] = "partial"
            with self.assertRaisesRegex(ValueError, "not comparable"):
                E.compare_reports(baseline, candidate)
            candidate = copy.deepcopy(baseline)
            candidate["provenance"]["corpusManifestHash"] = "drift"
            with self.assertRaisesRegex(ValueError, "corpusManifestHash"):
                E.compare_reports(baseline, candidate)

    def test_chunk_settings_comparison_fixes_model_and_reports_evidence_changes(self):
        import copy
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            baseline = E.evaluate(vault, gold)
            baseline["provenance"]["modelDigest"] = "same-model"
            baseline["provenance"]["caches"]["chunks.json"] = {"embeddingInputScheme": "fixture",
                "settings": {"algorithm": "fixture", "maxChars": 1800, "targetChars": 1000}}
            for row in baseline["queries"]:
                row["semanticStatus"] = "complete"
                row["methods"]["rrf"] = copy.deepcopy(row["methods"]["bm25"])
                row["methods"]["rrf"]["evidence"].update({"answerHit": 0, "fullSpanAnswerHit": 0})
            candidate = copy.deepcopy(baseline)
            candidate["provenance"]["caches"]["chunks.json"]["settings"]["targetChars"] = 1600
            candidate["queries"][0]["methods"]["rrf"]["evidence"]["fullSpanAnswerHit"] = 1
            with self.assertRaisesRegex(ValueError, "settings"):
                E.compare_reports(baseline, candidate)
            compared = E.compare_reports(baseline, candidate, vary="chunk-settings")
            self.assertEqual(compared["vary"], "chunk-settings")
            self.assertEqual(compared["evidenceChanges"],
                             [{"id": "archive", "language": "en", "fullSpanAnswerHit": [0, 1]}])
            other_model = copy.deepcopy(candidate)
            other_model["provenance"]["modelDigest"] = "other-model"
            with self.assertRaisesRegex(ValueError, "model"):
                E.compare_reports(baseline, other_model, vary="chunk-settings")
            with self.assertRaisesRegex(ValueError, "differing settings"):
                E.compare_reports(baseline, copy.deepcopy(baseline), vary="chunk-settings")
            with self.assertRaisesRegex(ValueError, "vary"):
                E.compare_reports(baseline, candidate, vary="fusion")

    def test_full_span_answer_is_reported_beside_exposed_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            padding = "Background notes without the answer. " * 15
            answer = "Current value is 20."
            source = padding + answer
            (vault / "wiki/value.md").write_text(source)
            case = {"intent": "current", "queries": {"en": "current value", "it": "valore attuale"},
                    "targets": [{"path": "wiki/value.md", "evidence": [
                        {"start": 0, "end": len(padding), "text": padding, "label": "neither", "supportsAnswer": False},
                        {"start": len(padding), "end": len(source), "text": answer, "label": "current", "supportsAnswer": True}]}]}
            excerpt, _ = E.CLI.INDEX_MODULE.projection.render_span(source, 0, len(source))
            result = {"path": "wiki/value.md", "charStart": 0, "charEnd": len(source), "excerpt": excerpt}
            score = E.evidence_metrics([result], case, vault)
            self.assertNotIn(answer, excerpt)
            self.assertEqual((score["answerHit"], score["ku@1"]), (0, 0))
            self.assertEqual((score["fullSpanAnswerHit"], score["fullSpanKu@1"]), (1, 1))
            short = {"path": "wiki/value.md", "charStart": 0, "charEnd": len(padding) + 5,
                     "excerpt": E.CLI.INDEX_MODULE.projection.render_span(source, 0, len(padding) + 5)[0]}
            self.assertIsNone(E.evidence_metrics([short], case, vault)["fullSpanAnswerHit"],
                              "a truncated answer span stays unjudgeable")

    def test_candidate_window_offsets_enable_review_without_changing_chunk_span(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / "wiki").mkdir()
            padding = "Background notes. " * 30
            answer = "Current value is 20."
            source = padding + answer + " All workers use this value."
            (vault / "wiki/value.md").write_text(source)
            case = {"intent": "current", "queries": {"en": "current value", "it": "current value"},
                    "targets": [{"path": "wiki/value.md", "evidence": [
                        {"start": 0, "end": len(padding), "text": padding, "label": "neither", "supportsAnswer": False},
                        {"start": len(padding), "end": len(source), "text": source[len(padding):],
                         "label": "current", "supportsAnswer": True}]}]}
            excerpt, start, end = E.R.semantic_excerpt("current value", source, 0, len(source))
            result = {"path": "wiki/value.md", "charStart": 0, "charEnd": len(source), "excerpt": excerpt}
            self.assertIn(answer, excerpt)
            self.assertIsNone(E.evidence_metrics([result], case, vault)["answerHit"],
                              "an unbound non-prefix excerpt is not evidence")
            result.update(excerptStart=start, excerptEnd=end)
            score = E.evidence_metrics([result], case, vault)
            self.assertEqual(score["answerHit"], 1)
            self.assertEqual(score["fullSpanAnswerHit"], 1)
            with self.assertRaisesRegex(ValueError, "excerpt span"):
                E.evidence_metrics([{**result, "excerptEnd": len(source) + 1}], case, vault)

    def test_required_pages_need_every_page_within_k(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            second = "# Second\n\nRelated value is 30.\n"
            (vault / "wiki/second.md").write_text(second)
            case = gold["intents"][0]
            case["targets"].append({"path": "wiki/second.md", "hash": E.digest(second.encode()), "evidence": [
                {"start": 0, "end": len(second), "text": second, "label": "current", "supportsAnswer": True}]})
            for invalid in [["wiki/archive.md"], ["wiki/archive.md", "wiki/missing.md"],
                            ["wiki/archive.md", "wiki/archive.md"]]:
                case["requiredPages"] = invalid
                with self.assertRaisesRegex(ValueError, "required pages"):
                    E.validate_gold(gold, vault)
            case["requiredPages"] = ["wiki/archive.md", "wiki/second.md"]
            E.validate_gold(gold, vault)
            E.CLI.INDEX_MODULE.build(vault)
            results = [{"path": p, "score": 1, "lineStart": 1, "lineEnd": 1, "excerpt": ""}
                       for p in ["wiki/archive.md", "wiki/other.md", "wiki/second.md"]]
            response = {"results": results, "fallback": None, "freshness": "current-by-hash"}
            with patch.object(E.CLI, "search", return_value=response):
                report = E.evaluate(vault, gold)
            self.assertEqual(report["queries"][0]["methods"]["bm25"]["requiredMetrics"],
                             {"allRequired@1": 0, "allRequired@3": 1, "allRequired@10": 1})
            self.assertEqual(report["queries"][0]["methods"]["bm25"]["metrics"]["hit@1"], 1)
            summary = report["summary"]["en"]["all"]["bm25"]["required"]
            self.assertEqual(summary, {"queries": 1, "means": {"allRequired@1": 0, "allRequired@3": 1, "allRequired@10": 1}})
            self.assertIsNone(E.required_metrics(results, None, [1]))

    def test_drift_unsafe_paths_and_unpaired_queries_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            source, gold = self.fixture(vault)
            E.validate_gold(gold, vault)
            (vault / "wiki/archive.md").write_text(source + "changed")
            with self.assertRaisesRegex(ValueError, "drift"):
                E.validate_gold(gold, vault)
            gold["intents"][0]["targets"][0]["path"] = "../private.md"
            with self.assertRaises(ValueError):
                E.validate_gold(gold, vault)
            gold["intents"][0]["queries"].pop("it")
            with self.assertRaises(ValueError):
                E.validate_gold(gold, vault)

    def test_offline_run_is_read_only_and_paired(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
            with patch.object(E.R, "semantic_candidates", side_effect=AssertionError("no inference")):
                report = E.evaluate(vault, gold, live=False, repeats=2)
            self.assertEqual(len(report["queries"]), 2)
            self.assertEqual(report["provenance"]["hardware"], "unknown")
            self.assertEqual(before, {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()})
            self.assertEqual(set(report["summary"]), {"en", "it"})

    def test_offline_bm25_ignores_corrupt_optional_semantic_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            (vault / ".vault-meta/retrieval/chunks.json").write_text("broken optional cache")
            with patch.object(E.CHUNKS, "model_digest", side_effect=AssertionError("offline identity request")):
                report = E.evaluate(vault, gold)
            self.assertIn("error", report["provenance"]["caches"]["chunks.json"])
            self.assertTrue(all(set(r["methods"]) == {"bm25"} for r in report["queries"]))

    def test_missing_identity_is_failed_not_semantic_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            with patch.object(E.CHUNKS, "model_digest", return_value=None):
                report = E.evaluate(vault, gold, live=True)
            for row in report["queries"]:
                self.assertEqual(row["semanticStatus"], "unavailable")
                self.assertNotIn("rrf", row["methods"])

    def test_fake_loopback_partial_coverage_and_query_only_inference(self):
        from http.server import HTTPServer
        import threading
        from test_hybrid_retrieval import QueryEmbedding
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve()
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            QueryEmbedding.model_digest = "digest"
            QueryEmbedding.model_name = "fixture"
            QueryEmbedding.failing = QueryEmbedding.tags_failing = False
            server = HTTPServer(("127.0.0.1", 0), QueryEmbedding)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}"
            try:
                (vault / "wiki/other.md").write_text("# Other\n" + "\n".join(
                    f"Paragraph {index}. " + ("distinct semantic content " * 35) for index in range(8)))
                E.CLI.INDEX_MODULE.build(vault)
                model = "embeddinggemma-2:270m"
                QueryEmbedding.model_name = model
                E.CHUNKS.build(vault, url, model, prompt=E.PROFILES.resolve_profile("auto", model))
                default = E.evaluate(vault, gold, live=True, endpoint=url)
                self.assertTrue(all(row["semanticStatus"] == "complete" for row in default["queries"]))
                raw = E.evaluate(vault, gold, live=True, endpoint=url, prompt={})
                self.assertTrue(all(row["semanticStatus"] == "unavailable" for row in raw["queries"]))
                QueryEmbedding.model_name = "fixture"
                E.CHUNKS.build(vault, url, "fixture")
                complete = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url)
                self.assertTrue(all(row["semanticStatus"] == "complete" for row in complete["queries"]))
                cache_path = vault / ".vault-meta/retrieval/chunks.json"
                saved_cache = cache_path.read_bytes()
                cache = json.loads(saved_cache)
                cache["pages"].pop("wiki/archive.md")
                cache_path.write_text(json.dumps(cache))
                missing_record = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url)
                self.assertTrue(all(row["semanticStatus"] == "partial" for row in missing_record["queries"]))
                cache = json.loads(saved_cache)
                self.assertGreater(len(cache["pages"]["wiki/other.md"]["chunks"]), 1)
                cache["pages"]["wiki/other.md"]["chunks"].pop()
                cache_path.write_text(json.dumps(cache))
                missing_tail = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url)
                self.assertTrue(all(row["semanticStatus"] == "partial" for row in missing_tail["queries"]))
                cache = json.loads(saved_cache)
                cache["pages"]["wiki/archive.md"]["chunks"][0]["vector"] = [1.0, 2.0, 3.0]
                cache_path.write_text(json.dumps(cache))
                bad_dimension = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url)
                self.assertTrue(all(row["semanticStatus"] == "partial" for row in bad_dimension["queries"]))
                cache_path.write_bytes(saved_cache)
                (vault / "wiki/missing.md").write_text("# Missing\nNot built semantically.\n")
                E.CLI.INDEX_MODULE.build(vault)
                with patch.object(E.CHUNKS, "embeddings", wraps=E.CHUNKS.embeddings) as embed:
                    report = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url, repeats=2)
                self.assertEqual(embed.call_count, 4)
                self.assertTrue(all(len(c.args[0]) == 1 for c in embed.call_args_list))
                for row in report["queries"]:
                    self.assertEqual(row["semanticStatus"], "partial")
                    self.assertIn("rrf", row["methods"])
                    self.assertEqual(len(row["latencySeconds"]), 2)
                QueryEmbedding.failing = True
                failed = E.evaluate(vault, gold, live=True, model="fixture", endpoint=url)
                self.assertTrue(all(r["semanticStatus"] == "failed" for r in failed["queries"]))
                self.assertTrue(all(set(r["methods"]) == {"bm25"} for r in failed["queries"]))
            finally:
                QueryEmbedding.failing = False
                server.shutdown()
                thread.join()
                server.server_close()

    def test_date_policy_keeps_live_evaluation_lexical(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            _, gold = self.fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            case = gold["intents"][0]
            case["intent"] = "historical"
            case["queries"] = {"en": "Archive 2025-02-14", "it": "Archivio 2025-02-14"}
            with patch.object(E.CHUNKS, "model_digest", return_value=None), patch.object(E.CHUNKS, "embeddings", side_effect=AssertionError("date inference")):
                report = E.evaluate(vault, gold, live=True)
            self.assertTrue(all(r["semanticStatus"] == "lexical-date-policy" for r in report["queries"]))
            self.assertTrue(all(set(r["methods"]) == {"bm25"} for r in report["queries"]))

    def test_fixed_fusion_matches_production(self):
        lexical = [("wiki/a.md", 2), ("wiki/b.md", 1)]
        semantic = [("wiki/b.md", .9, 0, {}), ("wiki/c.md", .8, 0, {})]
        ranked, _ = E.R.fuse_ranks(lexical, semantic)
        self.assertEqual(ranked, ["wiki/b.md", "wiki/a.md", "wiki/c.md"])
        self.assertEqual(E.R.fuse_ranks(lexical, semantic), E.R.fuse_ranks(lexical, semantic))

    def test_bootstrap_resamples_intents_not_translations(self):
        rows = [{"id": "a", "language": lang, "difference": 1} for lang in ["en", "it"]]
        rows += [{"id": "b", "language": lang, "difference": -1} for lang in ["en", "it"]]
        result = E.paired_interval(rows, samples=100)
        self.assertEqual(result["intents"], 2)
        self.assertEqual(result["mean"], 0)
        self.assertEqual(result["interval95"], [-1, 1])


class PassageExperimentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.experiment = load_source("test_passage_experiment", str(root / "experiments/passage-exposure/experiment.py"))
        cls.report = cls.experiment.experiment()
        cls.rows = {(row["id"], row["language"]): row["policies"] for row in cls.report["rows"]}

    def test_repeatable_offline_report_and_explicit_provenance(self):
        with patch("urllib.request.build_opener", side_effect=AssertionError("no network")):
            self.assertEqual(self.report, self.experiment.experiment())
        self.assertFalse(self.report["liveModelQualityEvaluated"])
        self.assertFalse(self.report["freshHoldoutEvaluated"])
        self.assertIsNone(self.report["model"])
        self.assertIsNone(self.report["cache"])
        self.assertEqual(self.report["fixtureHash"], "fcb4e8781f933361442de101e515fd230f41b65cf29c5adef4770a33fc247b7a")
        self.assertEqual(len(self.report["sourceHashes"]), 11)
        self.assertEqual(len(self.report["rows"]), 16)

    def test_rendering_and_selection_failures_are_distinct(self):
        late = self.rows["late-answer", "en"]
        self.assertTrue(late["prefix"]["targetContainsSpan"])
        self.assertFalse(late["prefix"]["targetSpanExposed"])
        self.assertTrue(late["query-paragraph"]["targetSpanExposed"])
        wrong = self.rows["wrong-chunk", "en"]
        self.assertFalse(wrong["prefix"]["targetContainsSpan"])
        self.assertFalse(wrong["query-paragraph"]["targetSpanExposed"])
        self.assertTrue(wrong["lexical-chunk-prefix"]["targetSpanExposed"])
        self.assertEqual(wrong["lexical-chunk-prefix"]["cutoffs"]["1"]["targetSpanExposed"], 0)
        self.assertEqual(wrong["lexical-chunk-prefix"]["cutoffs"]["3"]["targetSpanExposed"], 1)

    def test_metadata_removal_has_a_measured_counterexample(self):
        for language in ("en", "it"):
            displacement = self.rows["metadata-displacement", language]
            metadata = self.rows["metadata-answer", language]
            self.assertFalse(displacement["prefix"]["targetSpanExposed"])
            self.assertTrue(displacement["body-prefix"]["targetSpanExposed"])
            self.assertTrue(metadata["prefix"]["targetSpanExposed"])
            self.assertFalse(metadata["body-prefix"]["targetSpanExposed"])

    def test_temporal_unknown_and_language_limits_survive_scoring(self):
        self.assertEqual(self.rows["temporal-correction", "en"]["query-paragraph"]["targetLabel"], "current")
        self.assertEqual(self.rows["temporal-correction", "it"]["query-paragraph"]["targetLabel"], "stale")
        self.assertEqual(self.rows["long-context", "en"]["query-paragraph"]["targetLabel"], "unjudgeable")
        for language, expected in (("en", 5), ("it", 3)):
            summary = self.report["summary"][language]
            self.assertEqual(summary["query-paragraph"]["cutoffs"]["3"]["targetSpanExposed"], expected)
            for policy in summary.values():
                self.assertEqual(policy["cutoffs"]["1"]["pageHits"], 4)
                self.assertEqual(policy["cutoffs"]["3"]["pageHits"], 8)
                self.assertEqual(policy["cutoffs"]["3"]["unknownResults"], 17)
                self.assertEqual(policy["cutoffs"]["3"]["judgedResults"], 7)
            self.assertEqual(summary["prefix"]["cutoffs"]["3"]["answerUnknown"], 6)

    def test_original_crlf_coordinates_and_character_budget(self):
        fixture = json.loads((self.experiment.HERE / "fixtures.json").read_bytes())
        source = "".join(next(case for case in fixture["cases"] if case["id"] == "unicode-crlf")["chunks"])
        window = self.rows["unicode-crlf", "en"]["query-paragraph"]["targetWindow"]
        self.assertIn("\r\n", source)
        self.assertEqual(source[window["charStart"]:window["charEnd"]], "Caffè retention is 12 days.\r\n")
        for row in self.report["rows"]:
            for policy in row["policies"].values():
                self.assertLessEqual(len(policy["targetWindow"]["excerpt"]), 360)
                self.assertLessEqual(policy["returnedCharacters"], 3 * 360)


if __name__ == "__main__":
    unittest.main()
