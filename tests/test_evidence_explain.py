from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import evidence_explain as explain
import evidence_ledger as ledger
import maintenance


class ExplainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()
        self.path = "wiki/example.md"
        (self.vault / self.path).write_text("---\ntype: Note\nx-page-id: page-one\nstatus: draft\nclaims: [claim-one, claim-missing]\nsources:\n  - resource: wiki/missing.md\n---\nPage.\n")
        self.pages, hashes = maintenance.scan(self.vault, include_links=False)
        self.hashes = dict(hashes)
        self.source = ledger.make_source("https://example.test/a", b"a", freshness="stale")
        self.claim = ledger.make_claim("claim-one", "Recorded statement", support=[self.source["id"]],
                                       contradictions=["source-000000000000000000000000"])
        self.records = {r["id"]: r for r in (self.source, self.claim)}

    def run_explain(self, **kwargs):
        return explain.explain(self.vault, self.records, self.pages, self.hashes, page=self.path, **kwargs)

    def test_claim_sources_missing_and_read_only(self):
        before = (self.vault / self.path).read_bytes()
        result = self.run_explain()
        self.assertEqual(result["status"], "draft")
        self.assertIn("do not establish truth", result["scope"])
        self.assertEqual(result["pageHash"], "sha256:" + hashlib.sha256(before).hexdigest())
        items = result["items"]
        self.assertTrue(any(x.get("relation") == "support" and x["freshness"] == "stale" for x in items))
        self.assertTrue(any(x.get("relation") == "contradictions" and x["state"] == "missing-source-record" for x in items))
        self.assertTrue(any(x["state"] == "missing-claim-record" for x in items))
        clipped = self.run_explain(limit=1)
        self.assertTrue(clipped["truncated"])
        self.assertEqual(clipped["items"][0]["relationCounts"], {"support": 1, "contradictions": 1})
        self.assertTrue(any(x["state"] == "missing" for x in items))
        self.assertTrue(any(x["state"] == "no-reconciliation-recorded" for x in items))
        self.assertEqual(before, (self.vault / self.path).read_bytes())
        json.dumps(result)

    def test_reconciliation_checks_links_and_page_hash(self):
        asset = ledger.make_asset("asset-one", "root-one", "file.txt")
        local_source = ledger.make_source("local:root-one/file.txt", b"a")
        observation = ledger.make_observation(asset, local_source, "2026-01-01T00:00:00Z")
        baseline = ledger.make_baseline(self.path, asset["id"], [{"observationId": observation["id"],
            "sourceId": local_source["id"], "contentHash": local_source["contentHash"],
            "pageHash": "sha256:" + self.hashes[self.path], "pageBatchId": "batch-one",
            "reconciledAt": "2026-01-02T00:00:00Z", "outcome": "no-change"}])
        self.records.update({r["id"]: r for r in (asset, local_source, observation, baseline)})
        item = next(x for x in self.run_explain()["items"] if x["kind"] == "reconciliation")
        self.assertEqual((item["state"], item["pageState"], item["issues"]), ("declared-reconciliation", "unchanged", []))
        entry = {**baseline["history"][0], "contentHash": "sha256:" + "0" * 64}
        self.records[baseline["id"]] = {**baseline, "history": [entry]}
        item = next(x for x in self.run_explain()["items"] if x["kind"] == "reconciliation")
        self.assertEqual(item["issues"], ["broken-baseline-history-link", "broken-baseline-source-link"])
        self.records[baseline["id"]] = baseline
        del self.records[observation["id"]]
        self.hashes[self.path] = "0" * 64
        item = next(x for x in self.run_explain()["items"] if x["kind"] == "reconciliation")
        self.assertEqual(item["pageState"], "changed")
        self.assertIn("missing-observation-record", item["issues"])

    def test_legacy_mismatched_identity_is_visible_everywhere(self):
        asset = ledger.make_asset("asset-one", "root-one", "file.txt")
        source = ledger.make_source("local:root-one/file.txt", b"a")
        observation = ledger.make_observation(asset, source, "2026-01-01T00:00:00Z")
        baseline = ledger.make_baseline(self.path, asset["id"], [{"observationId": observation["id"],
            "sourceId": source["id"], "contentHash": source["contentHash"],
            "pageHash": "sha256:" + self.hashes[self.path], "pageBatchId": "batch-one",
            "reconciledAt": "2026-01-02T00:00:00Z", "outcome": "updated"}])
        source["locator"] = "local:root-one/changed.txt"
        other = ledger.make_source("https://example.test/other", b"other")
        other["locator"] = "https://example.test/changed"
        claim = ledger.make_claim("claim-one", "Statement", support=[source["id"]], contradictions=[other["id"]])
        self.records.update({r["id"]: r for r in (asset, source, other, observation, baseline, claim)})
        self.pages[self.path]["meta"]["sources"] = [{"id": source["id"]}]
        items = self.run_explain()["items"]
        edges = [item for item in items if item["kind"] == "claim-evidence"]
        self.assertEqual({edge["relation"] for edge in edges}, {"support", "contradictions"})
        self.assertTrue(all(edge["state"] == "invalid-source-identity" for edge in edges))
        ref = next(item for item in items if item["kind"] == "page-source")
        self.assertEqual(ref["state"], "invalid-source-identity")
        self.assertIn("invalid-source-identity", ref["issues"])
        reconciliation = next(item for item in items if item["kind"] == "reconciliation")
        self.assertIn("invalid-source-identity", reconciliation["issues"])

    def test_clipped_fields_are_explicit(self):
        meta = self.pages[self.path]["meta"]
        meta["status"] = "s" * 1001
        meta["sources"] = ["r" * 1001]
        self.claim["statement"] = "statement " * 150
        self.claim["uncertainty"] = "qualifier " * 150
        result = self.run_explain()
        self.assertEqual(result["clippedFields"], ["status"])
        claim = next(item for item in result["items"] if item["kind"] == "claim" and item["id"] == "claim-one")
        self.assertEqual(claim["clippedFields"], ["statement", "uncertainty"])
        self.assertEqual(len(claim["statement"]), 1000)
        reference = next(item for item in result["items"] if item["kind"] == "page-source")
        self.assertEqual(reference["clippedFields"], ["resource"])
        self.assertFalse(result["truncated"])

    def test_source_reference_semantics_and_bundle_version(self):
        meta = self.pages[self.path]["meta"]
        meta["sources"] = ["old", {"id": self.source["id"]}]
        meta["resource"] = "wiki/missing.md"
        index = self.vault / "wiki/index.md"
        for version, expected in (("0.2", "legacy-source-unchecked"), ("0.3", "invalid-legacy-provenance")):
            index.write_text(f'---\nokf_version: "{version}"\n---\n')
            refs = [item for item in self.run_explain()["items"] if item["kind"] == "page-source"]
            self.assertEqual([item["state"] for item in refs], ["missing", expected, "ledger-source-stale"])
        meta.pop("resource")
        meta["sources"] = {"resource": "wiki/missing.md"}
        ref = next(item for item in self.run_explain()["items"] if item["kind"] == "page-source")
        self.assertEqual(ref["state"], "invalid-source-metadata")
        index.write_text('---\nokf_version: "9.9"\n---\n')
        with self.assertRaisesRegex(ValueError, "invalid root index"):
            self.run_explain()

    def test_source_paths_resolve_from_the_citing_page(self):
        wiki = self.vault / "wiki"
        (wiki / "t").mkdir()
        (wiki / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
        for name in ("t/b.md", "c.md"):
            (wiki / name).write_text("---\ntype: Note\n---\n")
        values = ["./b.md", "../c.md", "/c.md", "b.md", "./gone.md", "../../../etc/x"]
        (wiki / "t/a.md").write_text(
            "---\ntype: Note\nsources:\n" + "".join(f"  - resource: {value}\n" for value in values) + "---\n")
        pages, hashes = maintenance.scan(self.vault, include_links=False)
        items = explain.explain(self.vault, {}, pages, dict(hashes), page="wiki/t/a.md")["items"]
        self.assertEqual({item["resource"]: item["state"] for item in items if item["kind"] == "page-source"},
                         dict(zip(values, ["resolved-in-vault", "resolved-in-vault", "resolved-in-vault",
                                           "resolved-in-vault", "missing", "unsafe-or-unresolved"])))

    def test_cli_explain_by_path(self):
        env = {**os.environ, "OBSIDIAN_AGENT_CONFIG": str(self.vault / "absent-config.json")}
        result = subprocess.run([sys.executable, str(ROOT / "scripts/obsidian-second-brain.py"),
                                 "evidence", "explain", "--vault", str(self.vault),
                                 "--page", self.path, "--limit", "3", "--json"],
                                capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(json.loads(result.stdout)["page"], self.path)
        by_id = subprocess.run([sys.executable, str(ROOT / "scripts/obsidian-second-brain.py"),
                                "evidence", "explain", "--vault", str(self.vault),
                                "--page-id", "page-one", "--json"],
                               capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(by_id.returncode, 0, by_id.stderr + by_id.stdout)
        self.assertEqual(json.loads(by_id.stdout)["page"], self.path)

    def test_limit_and_invalid_inputs(self):
        result = self.run_explain(limit=2)
        self.assertEqual(len(result["items"]), 2)
        self.assertTrue(result["truncated"])
        for limit in (0, 101, True, 1.5):
            with self.assertRaises(ValueError):
                self.run_explain(limit=limit)
        with self.assertRaises(ValueError):
            explain.explain(self.vault, self.records, self.pages, self.hashes, page="wiki/../secret.md")
        self.hashes[self.path] = "sha256:" + "0" * 64
        with self.assertRaises(ValueError):
            self.run_explain()

    def test_empty_metadata_is_not_evidence_of_truth(self):
        self.pages[self.path]["meta"] = {}
        items = self.run_explain()["items"]
        self.assertEqual([x["state"] for x in items], ["no-claims-recorded", "no-page-sources-recorded", "no-reconciliation-recorded"])


if __name__ == "__main__":
    unittest.main()
