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

class EvaluationExperimentTests(unittest.TestCase):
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
