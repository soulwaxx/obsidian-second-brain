"""Repeatable offline semantic benchmark contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BENCHMARK = ROOT / "scripts/benchmark-semantic-retrieval.py"
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
chunks = load_source("benchmark_heading_chunks", str(ROOT / "scripts/semantic-chunks.py"))

class SemanticBenchmarkTests(unittest.TestCase):
    def test_heading_baseline_is_not_semantic(self):
        source = "# T\nplain paragraph one.\nplain paragraph two.\n## Heading\nfinal.\n"
        baseline = chunks.heading_chunks("wiki/t.md", source, max_chars=100)
        self.assertTrue(any("Heading" in chunk["text"] for chunk in baseline))
        self.assertTrue(all(chunk["strategy"] == "heading-baseline-v1" for chunk in baseline))

    def test_benchmark_imports_with_deprecations_as_errors(self):
        code = ("from module_loading import load_source\n"
                f"load_source('warning_fixture_benchmark', {str(BENCHMARK)!r})")
        env = {**os.environ, "PYTHONPATH": str(ROOT / "scripts")}
        with tempfile.TemporaryDirectory() as temporary:
            env.update({"OBSIDIAN_AGENT_CONFIG": str(Path(temporary) / "absent.json"),
                        "OBSIDIAN_VAULT_PATH": ""})
            result = subprocess.run([sys.executable, "-W", "error::DeprecationWarning", "-c", code],
                                    cwd=temporary, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deterministic_benchmark_covers_retrieval_and_freshness_cases(self):
        runs = [subprocess.run([sys.executable, str(BENCHMARK), "--json"], check=True,
                               text=True, capture_output=True).stdout for _ in range(2)]
        self.assertEqual(runs[0], runs[1], "the checked-in fixture report is repeatable")
        report = json.loads(runs[0])
        self.assertFalse(report["liveModelQualityEvaluated"])
        self.assertIn("not evidence of natural-language model quality", report["interpretation"])
        cases = {item["case"]: item for item in report["cases"]}
        self.assertEqual(set(cases), {"exact-name", "paraphrase", "paraphrase-role", "date", "long-page-tail", "update-freshness"})
        for name in ("exact-name", "paraphrase", "paraphrase-role", "date", "long-page-tail"):
            for method in ("semantic", "headingBaseline"):
                self.assertIsNotNone(cases[name][method]["evidenceRank"], (name, method))
        self.assertTrue(cases["update-freshness"]["staleEntryRejected"])


if __name__ == "__main__":
    unittest.main()
