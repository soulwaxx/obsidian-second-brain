from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
MODULE = load_source(
    "evidence_reports_test", str(ROOT / "scripts/evidence_reports.py")
)
CLI = ROOT / "scripts/obsidian-second-brain.py"
LEDGER = load_source(
    "evidence_report_ledger_test", str(ROOT / "scripts/evidence_ledger.py")
)
LINT = load_source("evidence_report_lint_test", str(ROOT / "skills/wiki/scripts/okf_mw/lint.py"))
EXPLAIN = load_source("evidence_report_explain_test", str(ROOT / "scripts/evidence_explain.py"))
MAINTENANCE = load_source("evidence_report_maintenance_test", str(ROOT / "scripts/maintenance.py"))

RESOLVED, MISSING = "resolved-in-vault", "missing"
EXTERNAL, UNSAFE = "external-unchecked", "unsafe-or-unresolved"


class EvidenceReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.config = self.root / "properties.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")

    def test_string_sources_follow_declared_bundle_version(self):
        wiki = self.vault / "wiki"
        (wiki / "page.md").write_text("---\ntype: note\nsources: [old-source]\n---\n# Page\n")
        for version, expected in (("0.2", "legacy-source-unchecked"), ("0.3", "invalid-legacy-provenance")):
            (wiki / "index.md").write_text(f'---\nokf_version: "{version}"\n---\n')
            report = MODULE.build_report(self.vault)
            page = next(item for item in report["pages"] if item["path"] == "wiki/page.md")
            self.assertEqual(page["references"][0]["state"], expected)
            self.assertEqual("invalid-legacy-provenance" in page["issues"], version == "0.3")

    def test_invalid_present_root_is_reported_instead_of_legacy_classification(self):
        wiki = self.vault / "wiki"
        (wiki / "page.md").write_text("---\ntype: Note\nsources: [old-source]\n---\n")
        root = wiki / "index.md"
        self.assertEqual(MODULE.build_report(self.vault)["pages"][0]["references"][0]["state"],
                         "legacy-source-unchecked")
        for content in ('---\nokf_version: "9.9"\n---\n', '---\nokf_version: [\n---\n'):
            root.write_text(content)
            with self.assertRaisesRegex(MODULE.ReportError, "invalid root index frontmatter"):
                MODULE.build_report(self.vault)
        root.unlink()
        root.symlink_to(wiki / "page.md")
        with self.assertRaisesRegex(MODULE.ReportError, "cannot read root index frontmatter"):
            MODULE.build_report(self.vault)

    def write_record(self, record):
        path = self.vault / LEDGER.record_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def cli_report(self, vault=None, as_of="2026-06-01"):
        env = {**__import__("os").environ, "OBSIDIAN_AGENT_CONFIG": str(self.config)}
        args = [sys.executable, str(CLI), "evidence-report", "--as-of", as_of,
                "--vault", str(vault or self.vault), "--json"]
        return subprocess.run(args, env=env, text=True, capture_output=True, timeout=3)

    @staticmethod
    def snapshot(root):
        result = {}
        for path in root.rglob("*"):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                value = path.read_bytes()
            elif stat.S_ISLNK(info.st_mode):
                value = os.readlink(path)
            else:
                value = None
            result[path.relative_to(root).as_posix()] = (info.st_mode, info.st_mtime_ns, value)
        return result

    def test_missing_ledger_minimal_page_and_type_validity_are_independent_of_optional_metadata(self):
        page = self.vault / "wiki/minimal.md"
        page.write_text("---\ntype: Note\n---\nA minimal page.\n", encoding="utf-8")
        before = {p.relative_to(self.vault).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.vault.rglob("*") if p.is_file()}
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["ledger"]["state"], "missing")
        self.assertEqual(report["pages"][0]["structuralValidity"]["status"], "valid")
        self.assertEqual(report["pages"][0]["freshness"]["status"], "unknown")
        self.assertEqual(report["pages"][0]["references"], [])
        after = {p.relative_to(self.vault).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.vault.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertFalse((self.vault / "wiki/meta/evidence").exists())

    def test_as_of_staleness_review_and_source_reference_checks(self):
        source = LEDGER.make_source("https://example.test/notes/source.txt", b"snapshot", freshness="stale")
        self.write_record(source)
        claim = LEDGER.make_claim("claim-one", "A claim", support=[source["id"]],
                                  contradictions=["source-000000000000000000000000"])
        self.write_record(claim)
        (self.vault / "wiki/source.md").write_text("---\ntype: Note\n---\nSource page.\n", encoding="utf-8")
        page = self.vault / "wiki/report.md"
        page.write_text(
            "---\ntype: Note\nstale_after: 2026-05-31\nstatus: draft\nverified:\n  by: human:test\n  at: 2026-05-01\nclaims: [claim-one]\nsources:\n  - id: " + source["id"] + "\n  - id: absent-id\n    resource: wiki/missing.md\n  - id: linked-page\n    resource: wiki/source.md\n  - id: remote\n    resource: https://example.test/evidence\n---\nA cited claim.[^" + source["id"] + "] A dangling claim.[^missing-cite]\n", encoding="utf-8")
        report = MODULE.build_report(self.vault, "2026-06-01")
        by_path = {item["path"]: item for item in report["pages"]}
        item = by_path["wiki/report.md"]
        self.assertEqual(report["sources"][0]["freshness"], "stale")
        self.assertEqual(report["claims"][0]["evidence"][0]["state"], "stale")
        self.assertEqual(item["structuralValidity"]["status"], "valid")
        self.assertEqual(item["freshness"]["status"], "stale")
        self.assertEqual(item["review"]["verificationMetadata"], "present-unverified-by-report")
        self.assertEqual(item["claims"][0]["state"], "contradictory-evidence-recorded")
        self.assertIn("missing-source-record", item["claims"][0]["issues"])
        ref_states = [reference["state"] for reference in item["references"]]
        self.assertEqual(ref_states, ["ledger-source-stale", "missing", "resolved-in-vault", "external-unchecked"])
        self.assertEqual(item["citations"], [
            {"id": "missing-cite", "state": "missing-source-entry"},
            {"id": source["id"], "state": "source-entry-present"},
        ])
        self.assertIn("missing-citation-source-entry", item["issues"])
        self.assertIn("stale-source-record", item["issues"])
        self.assertIn("contradictory-evidence-recorded", item["issues"])

    def test_optional_asset_observation_and_per_pair_baseline_history_are_reported_read_only(self):
        observations = []
        assets = [LEDGER.make_asset("asset-one", "root-one", "folder/one.txt"),
                  LEDGER.make_asset("asset-two", "root-one", "folder/two.txt")]
        for index, asset in enumerate(assets, start=1):
            asset["producerExtension"] = {"preserve": index}
            source = LEDGER.make_source(
                f"local:{asset['rootId']}/{asset['locator']}", f"source bytes {index}".encode()
            )
            observation = LEDGER.make_observation(asset, source, f"2026-06-0{index}T12:00:00Z")
            self.write_record(asset)
            self.write_record(source)
            self.write_record(observation)
            observations.append((asset, source, observation))
        first_revision_source = LEDGER.make_source(
            f"local:{assets[0]['rootId']}/{assets[0]['locator']}", b"revised source bytes"
        )
        first_revision = LEDGER.make_observation(assets[0], first_revision_source, "2026-06-03T12:00:00Z")
        self.write_record(first_revision_source)
        self.write_record(first_revision)

        page_one = "wiki/page-one.md"
        page_two = "wiki/page-two.md"
        for page in (page_one, page_two):
            (self.vault / page).write_bytes(b"---\ntype: Note\n---\nBody\r\n")

        def baseline(page, asset, observation, source, batch, time, outcome="updated"):
            return LEDGER.make_baseline(page, asset["id"], [{
                "observationId": observation["id"], "sourceId": source["id"],
                "contentHash": observation["contentHash"], "pageHash": "sha256:" + "a" * 64,
                "pageBatchId": batch, "reconciledAt": time, "outcome": outcome,
            }])

        first, second = observations
        left = baseline(page_one, first[0], first[2], first[1], "batch-one", "2026-06-03T12:00:00Z")
        left["history"].append({**left["history"][0], "observationId": first_revision["id"],
                                "sourceId": first_revision_source["id"], "contentHash": first_revision["contentHash"],
                                "pageBatchId": "batch-two", "reconciledAt": "2026-06-04T12:00:00Z",
                                "outcome": "no-change"})
        left["futureExtension"] = "keep"
        right = baseline(page_two, second[0], second[2], second[1], "batch-three", "2026-06-05T12:00:00Z")
        self.write_record(left)
        self.write_record(right)
        before = self.snapshot(self.vault)

        report = MODULE.build_report(self.vault, "2026-06-06")
        self.assertEqual(report["ledgerSummary"]["assets"], 2)
        self.assertEqual(report["ledgerSummary"]["observations"], 3)
        self.assertEqual(report["ledgerSummary"]["baselines"], 2)
        self.assertEqual(report["assets"][0]["producerExtension"], {"preserve": 1})
        self.assertEqual(report["observations"][0]["reportState"],
                         "recorded-observation-not-reconciliation-or-review")
        self.assertEqual(report["baselines"][0]["reportState"],
                         "declared-reconciliation-not-factual-verification")
        page_reports = {page["path"]: page for page in report["pages"]}
        self.assertEqual(len(page_reports[page_one]["baselines"]), 1)
        history = page_reports[page_one]["baselines"][0]
        self.assertEqual(len(history["history"]), 2)
        self.assertEqual(history["latest"]["outcome"], "no-change")
        self.assertEqual(history["state"], "declared-reconciliation-not-factual-verification")
        self.assertEqual(page_reports[page_two]["baselines"][0]["assetId"], second[0]["id"])
        self.assertIsNone(page_reports[page_one]["review"]["status"])
        self.assertEqual(self.snapshot(self.vault), before)

    def test_malformed_known_optional_record_is_listed_as_invalid_without_mutation(self):
        malformed = {"schema": LEDGER.SCHEMA, "kind": "observation", "id": "observation-" + "a" * 24,
                     "assetId": "asset-bad", "rootId": "root", "locator": "file.bin",
                     "sourceId": "source-" + "b" * 24, "contentHash": "not-a-hash",
                     "observedAt": "2026-06-01T12:00:00Z", "review": {"status": "unreviewed"},
                     "unknownExtension": "kept on disk"}
        invalid_path = self.vault / f"wiki/meta/evidence/{malformed['id']}.json"
        invalid_path.parent.mkdir(parents=True, exist_ok=True)
        invalid_path.write_text(json.dumps(malformed), encoding="utf-8")
        (self.vault / "wiki/valid.md").write_text("---\ntype: Note\n---\nOK\n", encoding="utf-8")
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["ledger"]["invalidCount"], 1)
        self.assertIn("unsafe-or-invalid-ledger-record", report["ledger"]["invalidRecords"][0]["issues"])
        self.assertEqual(report["ledgerSummary"]["observations"], 0)
        self.assertEqual(report["pages"][0]["structuralValidity"]["status"], "valid")
        self.assertEqual(self.snapshot(self.vault), before)

    def test_malformed_optional_source_ids_are_reported_without_crashing(self):
        page = self.vault / "wiki/malformed-sources.md"
        page.write_text("---\ntype: Note\nsources:\n  - id: [not, a, scalar]\n---\nText.[^known]\n", encoding="utf-8")
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["pages"][0]["citations"], [{"id": "known", "state": "missing-source-entry"}])
        self.assertIn("invalid-source-reference", report["pages"][0]["issues"])

    def test_non_concept_markdown_warns_instead_of_failing_structural_validity(self):
        (self.vault / "wiki/README.md").write_text("# Readme\nNo frontmatter.\n", encoding="utf-8")
        (self.vault / "wiki/AGENTS.md").write_text("---\ntitle: Agents\n---\nRules.\n", encoding="utf-8")
        (self.vault / "wiki/concept.md").write_text("---\ntype: Note\n---\nBody\n", encoding="utf-8")
        report = MODULE.build_report(self.vault, "2026-06-01")
        pages = {item["path"]: item["structuralValidity"] for item in report["pages"]}
        for name in ("wiki/README.md", "wiki/AGENTS.md"):
            self.assertEqual(pages[name]["status"], "valid", name)
            self.assertEqual(pages[name]["issues"], [])
            self.assertIn("not a concept", pages[name]["warnings"][0]["message"])
        self.assertEqual(pages["wiki/concept.md"], {"status": "valid", "issues": []})

    def test_structural_validity_uses_the_vault_bundle_version_not_a_nested_wiki_folder(self):
        (self.vault / "wiki/index.md").write_text('---\nokf_version: "0.3"\n---\n', encoding="utf-8")
        for relative in ("wiki/page.md", "wiki/tools/wiki/page.md"):
            page = self.vault / relative
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text("---\ntype: Note\nstale_after: 2026-06-30T14:00:00\n---\nBody\n", encoding="utf-8")
        pages = {item["path"]: item["structuralValidity"]["status"]
                 for item in MODULE.build_report(self.vault, "2026-06-01")["pages"]}
        self.assertEqual(pages["wiki/page.md"], "invalid")
        self.assertEqual(pages["wiki/tools/wiki/page.md"], "invalid")

    def test_invalid_okf_structure_and_bad_optional_date_do_not_become_freshness_claims(self):
        page = self.vault / "wiki/invalid.md"
        page.write_text("---\ntitle: no type\nstale_after: yesterday\n---\nBody\n", encoding="utf-8")
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = report["pages"][0]
        self.assertEqual(item["structuralValidity"]["status"], "invalid")
        self.assertEqual(item["freshness"]["status"], "unknown")
        self.assertIn("invalid-stale-after", item["freshness"]["issues"])

    def test_missing_markdown_parser_has_actionable_error_and_leaves_doctor_available(self):
        modules = self.root / "without-parser"
        modules.mkdir()
        (modules / "markdown_it.py").write_text(
            "raise ModuleNotFoundError('No module named markdown-it-py', name='markdown_it')\n",
            encoding="utf-8",
        )
        env = {**os.environ, "OBSIDIAN_AGENT_CONFIG": str(self.config), "PYTHONPATH": str(modules)}
        report = subprocess.run(
            [sys.executable, str(CLI), "evidence-report", "--vault", str(self.vault), "--json"],
            env=env, text=True, capture_output=True, timeout=3,
        )
        self.assertEqual(report.returncode, 1)
        self.assertEqual(report.stderr, "")
        report_error = json.loads(report.stdout)
        self.assertEqual(report_error["code"], "dependency-missing")
        self.assertIn("evidence-report requires markdown-it-py", report_error["error"])
        self.assertIn("pip install 'markdown-it-py>=4.2.0,<5'", report_error["error"])
        doctor = subprocess.run(
            [sys.executable, str(CLI), "doctor", "--vault", str(self.vault), "--json"],
            env=env, text=True, capture_output=True, timeout=3,
        )
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertEqual(json.loads(doctor.stdout)["vault"], str(self.vault.resolve()))
        search = subprocess.run(
            [sys.executable, str(CLI), "search", "local query", "--vault", str(self.vault), "--json"],
            env=env, text=True, capture_output=True, timeout=3,
        )
        self.assertEqual(search.returncode, 0, search.stderr)
        self.assertEqual(json.loads(search.stdout)["results"], [])

    def test_cli_report_json_as_of_is_read_only(self):
        (self.vault / "wiki/minimal.md").write_text("---\ntype: Note\n---\nText\n", encoding="utf-8")
        env = {**__import__("os").environ, "OBSIDIAN_AGENT_CONFIG": str(self.config)}
        before = {p.relative_to(self.vault).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.vault.rglob("*") if p.is_file()}
        result = subprocess.run([sys.executable, str(CLI), "evidence-report", "--as-of", "2026-06-01",
                                 "--vault", str(self.vault), "--json"], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["asOf"], "2026-06-01")
        after = {p.relative_to(self.vault).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.vault.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.vault / ".vault-meta").exists())
        bad = subprocess.run([sys.executable, str(CLI), "evidence-report", "--as-of", "not-a-date",
                              "--vault", str(self.vault), "--json"], env=env, text=True, capture_output=True)
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(bad.stderr, "")
        bad_error = json.loads(bad.stdout)
        self.assertEqual(bad_error["code"], "command-error")
        self.assertIn("date", bad_error["error"])
        legacy = subprocess.run([sys.executable, str(CLI), "evidence-report", "--as-of", "not-a-date",
                                "--vault", str(self.vault)], env=env, text=True, capture_output=True)
        self.assertEqual(legacy.returncode, 1)
        self.assertEqual(legacy.stdout, "")
        self.assertIn("obsidian-second-brain: ", legacy.stderr)

    def test_ledger_namespace_ancestors_and_entries_never_follow_symlinks(self):
        outside = self.root / "outside"
        evidence = outside / "meta/evidence"
        evidence.mkdir(parents=True)
        record = LEDGER.make_source("https://example.test/OUTSIDE-PRIVATE-LOCATION", b"outside")
        outside_record = evidence / f"{record['id']}.json"
        outside_record.write_text(json.dumps(record), encoding="utf-8")
        outside_before = self.snapshot(outside)
        namespaces = self.vault / "wiki/meta/evidence"
        namespaces.mkdir(parents=True)
        (self.vault / "wiki/page.md").write_text("---\ntype: Note\n---\nText\n", encoding="utf-8")
        cases = ("wiki", "meta", "evidence", "entry")
        for case in cases:
            with self.subTest(case=case):
                if case == "wiki":
                    (self.vault / "wiki").rename(self.vault / "wiki-real")
                    (self.vault / "wiki").symlink_to(outside, target_is_directory=True)
                elif case == "meta":
                    (self.vault / "wiki/meta").rename(self.vault / "wiki/meta-real")
                    (self.vault / "wiki/meta").symlink_to(outside / "meta", target_is_directory=True)
                elif case == "evidence":
                    (self.vault / "wiki/meta/evidence").rename(self.vault / "wiki/meta/evidence-real")
                    (self.vault / "wiki/meta/evidence").symlink_to(evidence, target_is_directory=True)
                else:
                    (self.vault / "wiki/meta/evidence").mkdir(parents=True, exist_ok=True)
                    (self.vault / "wiki/meta/evidence" / outside_record.name).symlink_to(outside_record)
                before = self.snapshot(self.vault)
                try:
                    try:
                        report = MODULE.build_report(self.vault, "2026-06-01")
                        self.assertNotIn("OUTSIDE-PRIVATE-LOCATION", json.dumps(report))
                        if case in {"meta", "evidence"}:
                            self.assertEqual(report["ledger"]["state"], "unavailable")
                        elif case == "entry":
                            self.assertEqual(report["ledger"]["invalidCount"], 1)
                    except MODULE.ReportError:
                        self.assertEqual(case, "wiki")
                    result = self.cli_report()
                    self.assertNotIn("OUTSIDE-PRIVATE-LOCATION", result.stdout + result.stderr)
                    if case == "wiki":
                        self.assertNotEqual(result.returncode, 0)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.snapshot(self.vault), before)
                    self.assertEqual(self.snapshot(outside), outside_before)
                    self.assertFalse((self.vault / ".vault-meta").exists())
                finally:
                    if (self.vault / "wiki").is_symlink():
                        (self.vault / "wiki").unlink()
                        (self.vault / "wiki-real").rename(self.vault / "wiki")
                    if (self.vault / "wiki/meta").is_symlink():
                        (self.vault / "wiki/meta").unlink()
                        (self.vault / "wiki/meta-real").rename(self.vault / "wiki/meta")
                    if (self.vault / "wiki/meta/evidence").is_symlink():
                        (self.vault / "wiki/meta/evidence").unlink()
                        (self.vault / "wiki/meta/evidence-real").rename(self.vault / "wiki/meta/evidence")
                    entry = self.vault / "wiki/meta/evidence" / outside_record.name
                    if entry.is_symlink():
                        entry.unlink()
                    (self.vault / "wiki/meta/evidence").mkdir(parents=True, exist_ok=True)

    def test_v03_stale_after_compares_instants_and_preserves_legacy_days(self):
        root = self.vault / 'wiki/index.md'
        root.write_text('---\nokf_version: "0.3"\n---\n')
        values = {'earlier': '2026-06-01T01:59:59+02:00', 'same': '"2026-05-31T17:00:00-07:00"',
                  'later': '2026-05-31T17:00:01-07:00', 'day': '2026-06-01',
                  'naive': '2026-05-31T17:00:00'}
        for name, value in values.items():
            (self.vault / 'wiki' / f'{name}.md').write_text(f'---\ntype: Note\nstale_after: {value}\n---\nText\n')
        def statuses(report):
            return {Path(page['path']).stem: page['freshness']['status'] for page in report['pages']}
        current = 'current-through-as-of'
        expected = {'earlier': 'stale', 'same': current, 'later': current, 'day': current, 'naive': 'unknown'}
        self.assertEqual(statuses(MODULE.build_report(self.vault, '2026-06-01')), expected)
        result = self.cli_report(as_of='2026-06-01T02:00:00+02:00')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(statuses(json.loads(result.stdout)), expected)
        self.assertEqual(statuses(MODULE.build_report(self.vault, '2026-06-01T00:00:00.001Z'))['same'], 'stale')
        with self.assertRaises(MODULE.ReportError):
            MODULE.build_report(self.vault, '2026-06-01T00:00:00')
        root.write_text('---\nokf_version: "0.2"\n---\n')
        self.assertEqual(statuses(MODULE.build_report(self.vault, '2026-06-01')),
                         {'earlier': current, 'same': 'stale', 'later': 'stale', 'day': current, 'naive': 'stale'})

    def test_v03_full_fraction_precision_offsets_and_validation(self):
        root = self.vault / "wiki/index.md"
        root.write_text('---\nokf_version: "0.3"\n---\n')
        values = {
            "unquoted": "2026-06-01T00:00:00.0000001Z",
            "quoted": '"2026-05-31T17:00:00.000000100000-07:00"',
            "later": "2026-06-01T02:00:00.0000003+02:00",
            "day": "2026-06-01",
            "invalid-offset": '"2026-06-01T00:00:00.0000001+01:99"',
            "naive": '"2026-06-01T00:00:00.0000001"',
        }
        for name, value in values.items():
            (self.vault / "wiki" / f"{name}.md").write_text(
                f"---\ntype: Note\nstale_after: {value}\n---\nText\n")
        as_of = "2026-06-01T00:00:00.0000002Z"
        report = MODULE.build_report(self.vault, as_of)
        pages = {Path(page["path"]).stem: page["freshness"] for page in report["pages"]}
        self.assertEqual(report["asOf"], as_of)
        self.assertEqual(pages["unquoted"]["staleAfter"], values["unquoted"])
        for name in ("unquoted", "quoted"):
            self.assertEqual(pages[name]["status"], "stale")
        for name in ("later", "day"):
            self.assertEqual(pages[name]["status"], "current-through-as-of")
        for name in ("invalid-offset", "naive"):
            self.assertEqual(pages[name]["status"], "unknown")
            self.assertIn("invalid-stale-after", pages[name]["issues"])
        equal = MODULE.build_report(self.vault, "2026-06-01T02:00:00.000000100+02:00")
        equal_pages = {Path(page["path"]).stem: page["freshness"]["status"] for page in equal["pages"]}
        self.assertEqual(equal_pages["unquoted"], "current-through-as-of")
        self.assertEqual(equal_pages["quoted"], "current-through-as-of")
        result = self.cli_report(as_of=as_of)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout), report)
        for bad in ("2026-06-01T00:00:00.0000001+01:99", "2026-06-01T00:00:00.0000001"):
            with self.assertRaises(MODULE.ReportError):
                MODULE.build_report(self.vault, bad)
        root.write_text('---\nokf_version: "0.2"\n---\n')
        legacy = MODULE.build_report(self.vault, as_of)
        legacy_pages = {Path(page["path"]).stem: page["freshness"]["status"] for page in legacy["pages"]}
        self.assertEqual(legacy["asOf"], "2026-06-01")
        self.assertEqual(legacy_pages["unquoted"], "current-through-as-of")
        self.assertEqual(legacy_pages["quoted"], "stale")

    def test_v03_timestamp_boundaries_and_distinct_yaml_keys(self):
        (self.vault / "wiki/index.md").write_text('---\nokf_version: "0.3"\n---\n')
        page = self.vault / "wiki/boundary.md"
        for expiry, as_of, expected in (
            ("0001-01-01T00:00:00.0000001+01:00", "0001-01-01T00:00:00.0000002+01:00", "stale"),
            ("9999-12-31T23:59:59.0000002-01:00", "9999-12-31T23:59:59.0000001-01:00", "current-through-as-of"),
        ):
            with self.subTest(expiry=expiry):
                page.write_text("---\ntype: Note\nstale_after: " + expiry +
                                "\nextra:\n  2026-01-01T00:00:00Z: timestamp\n"
                                "  '2026-01-01T00:00:00Z': string\n---\nText\n")
                report = MODULE.build_report(self.vault, as_of)
                self.assertEqual(report["pages"][0]["freshness"]["status"], expected)

    def test_yaml_date_and_timestamp_frontmatter_is_json_safe_in_api_and_cli(self):
        values = (
            ("unquoted-date", "2026-05-31", "2026-05-31"),
            ("quoted-date", '"2026-05-31"', "2026-05-31"),
            ("unquoted-timestamp", "2026-05-31T12:00:00Z", "2026-05-31T12:00:00+00:00"),
            ("quoted-timestamp", '"2026-05-31T12:00:00Z"', "2026-05-31T12:00:00Z"),
        )
        for name, value, expected in values:
            with self.subTest(name=name):
                page = self.vault / "wiki" / f"{name}.md"
                page.write_text(f"---\ntype: Note\nstale_after: {value}\n---\nText\n", encoding="utf-8")
                before = self.snapshot(self.vault)
                report = MODULE.build_report(self.vault, date(2026, 6, 1))
                item = next(page for page in report["pages"] if page["path"].endswith(f"{name}.md"))
                self.assertEqual(item["structuralValidity"]["status"], "valid")
                self.assertEqual(item["freshness"]["status"], "stale")
                self.assertEqual(item["freshness"]["staleAfter"], expected)
                result = self.cli_report()
                self.assertEqual(result.returncode, 0, result.stderr)
                cli_item = next(page for page in json.loads(result.stdout)["pages"]
                                if page["path"].endswith(f"{name}.md"))
                self.assertEqual(cli_item, item)
                self.assertEqual(self.snapshot(self.vault), before)

    def test_middleware_frontmatter_delimiters_preserve_optional_report_metadata(self):
        variants = (
            ("bom", "\ufeff---\n", "---\n"),
            ("spaces", "---  \n", "---\n"),
            ("tabs", "---\t\r\n", "---\r\n"),
            ("crlf-closing-spaces", "---\r\n", "---  \r\n"),
        )
        for name, opening, closing in variants:
            with self.subTest(name=name):
                page = self.vault / "wiki" / f"{name}.md"
                body = f"type: Note\nstale_after: 2026-05-31\nsources:\n  - id: missing\n    resource: wiki/absent.md\n"
                page.write_text(opening + body + closing + "Text\n", encoding="utf-8")
                before = self.snapshot(self.vault)
                report = MODULE.build_report(self.vault, "2026-06-01")
                item = next(page for page in report["pages"] if page["path"].endswith(f"{name}.md"))
                self.assertEqual(item["structuralValidity"]["status"], "valid")
                self.assertEqual(item["freshness"]["status"], "stale")
                self.assertEqual(item["freshness"]["staleAfter"], "2026-05-31")
                self.assertEqual(item["references"], [{"id": "missing", "resource": "wiki/absent.md", "state": "missing"}])
                result = self.cli_report()
                self.assertEqual(result.returncode, 0, result.stderr)
                cli_item = next(page for page in json.loads(result.stdout)["pages"]
                                if page["path"].endswith(f"{name}.md"))
                self.assertEqual(cli_item, item)
                self.assertEqual(self.snapshot(self.vault), before)

    def test_ellipsis_closing_delimiter_is_reported_as_invalid(self):
        page = self.vault / "wiki" / "ellipsis.md"
        page.write_bytes(b"---\r\ntype: Note\r\nstale_after: 2026-05-31\r\n...  \r\nText\r\n")
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(row for row in report["pages"] if row["path"] == "wiki/ellipsis.md")
        self.assertEqual(item["structuralValidity"]["status"], "invalid")
        self.assertTrue(item["structuralValidity"]["issues"])
        self.assertEqual(item["freshness"]["status"], "unknown")
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(next(row for row in json.loads(result.stdout)["pages"] if row["path"] == "wiki/ellipsis.md"), item)
        self.assertEqual(self.snapshot(self.vault), before)

    def test_legacy_sources_remain_unchecked_without_false_invalid_findings(self):
        fixtures = (
            ("scalar", "sources: https://example.test/legacy-source"),
            ("string-list", "sources:\n  - https://example.test/legacy-source"),
            ("mixed", "sources:\n  - https://example.test/legacy-source\n  - id: page-ref\n    resource: wiki/absent.md"),
        )
        for name, source_yaml in fixtures:
            with self.subTest(name=name):
                page = self.vault / "wiki" / f"legacy-{name}.md"
                page.write_text(f"---\ntype: Note\n{source_yaml}\n---\nText\n", encoding="utf-8")
                before = self.snapshot(self.vault)
                report = MODULE.build_report(self.vault, "2026-06-01")
                item = next(page for page in report["pages"] if page["path"].endswith(f"legacy-{name}.md"))
                self.assertEqual(item["structuralValidity"]["status"], "valid")
                self.assertNotIn("invalid-source-metadata", item["issues"])
                self.assertNotIn("invalid-source-reference", item["issues"])
                self.assertEqual(item["references"][0]["state"], "legacy-source-unchecked")
                if name == "mixed":
                    self.assertEqual(item["references"][1]["state"], "missing")
                result = self.cli_report()
                self.assertEqual(result.returncode, 0, result.stderr)
                cli_item = next(page for page in json.loads(result.stdout)["pages"]
                                if page["path"].endswith(f"legacy-{name}.md"))
                self.assertEqual(cli_item, item)
                self.assertEqual(self.snapshot(self.vault), before)

    def test_yaml_frontmatter_reference_and_review_values_never_break_json_reports(self):
        page = self.vault / "wiki/unsafe-yaml-types.md"
        page.write_text(
            "---\ntype: Note\nstatus: 2026-05-31\nsources:\n  - id: 2026-05-31\n    resource: {nested: value}\n  - id: plain-id\n    resource: 2026-05-31T12:00:00Z\nclaims:\n  - 2026-05-31\n  - [nested, values]\n  - 2026-05-31T12:00:00Z\n---\nText\n",
            encoding="utf-8",
        )
        sibling = self.vault / "wiki/valid-sibling.md"
        sibling.write_text("---\ntype: Note\n---\nStill reported\n", encoding="utf-8")
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        json.dumps(report)
        item = next(page for page in report["pages"] if page["path"] == "wiki/unsafe-yaml-types.md")
        self.assertEqual(item["structuralValidity"]["status"], "invalid")
        self.assertEqual(item["review"]["status"], None)
        self.assertIn("invalid-review-status", item["issues"])
        self.assertEqual(item["references"][0]["id"], None)
        self.assertEqual(item["references"][0]["resource"], None)
        self.assertIn("invalid-source-id", item["references"][0]["issues"])
        self.assertEqual(item["references"][1]["resource"], None)
        self.assertIn("invalid-source-resource", item["references"][1]["issues"])
        self.assertEqual(item["claims"][0]["id"], None)
        self.assertEqual(item["claims"][0]["state"], "invalid-claim-reference")
        self.assertEqual(item["claims"][2]["id"], None)
        self.assertIn("wiki/valid-sibling.md", {page["path"] for page in report["pages"]})
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), report)
        self.assertEqual(self.snapshot(self.vault), before)

    def test_singleton_and_raw_resource_locators_are_inspected_read_only(self):
        (self.vault / ".raw").mkdir()
        (self.vault / ".raw/source.txt").write_text("raw bytes", encoding="utf-8")
        (self.vault / "wiki/existing.txt").write_text("local bytes", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("outside bytes", encoding="utf-8")
        (self.vault / "wiki/linked.txt").symlink_to(outside)
        page = self.vault / "wiki/sources.md"
        page.write_text("""---
type: source
resource: wiki/missing.txt
---
Source.
""", encoding="utf-8")
        bundle = self.vault / "wiki/bundle.md"
        bundle.write_text("""---
type: source
sources:
  - id: raw
    resource: .raw/source.txt
  - id: absent
    resource: .raw/absent.txt
  - id: external
    resource: https://example.test/source
  - id: linked
    resource: wiki/linked.txt
---
Bundle.
""", encoding="utf-8")
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        pages = {item["path"]: item for item in report["pages"]}
        self.assertEqual(pages["wiki/sources.md"]["references"], [
            {"id": None, "resource": "wiki/missing.txt", "state": "missing"}
        ])
        self.assertEqual([ref["state"] for ref in pages["wiki/bundle.md"]["references"]], [
            "resolved-in-vault", "missing", "external-unchecked", "unsafe-or-unresolved"
        ])
        self.assertEqual(self.snapshot(self.vault), before)

    def test_ledger_identity_does_not_hide_missing_or_conflicting_resource(self):
        source = LEDGER.make_source("https://example.test/canonical", b"ledger snapshot", freshness="current")
        self.write_record(source)
        page = self.vault / "wiki/ledger-link.md"
        page.write_text(
            f"---\ntype: Note\nsources:\n  - id: {source['id']}\n"
            f"    resource: wiki/missing.md\n  - id: {source['id']}\n"
            f"    resource: https://example.test/other\n  - id: {source['id']}\n"
            "    resource: https://example.test/canonical\n---\nText\n", encoding="utf-8"
        )
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        refs = report["pages"][0]["references"]
        self.assertEqual([ref["state"] for ref in refs], ["ledger-source-current"] * 3)
        self.assertEqual(refs[0]["resourceState"], "missing")
        self.assertIn("referenced-resource-missing", refs[0]["issues"])
        self.assertIn("ledger-resource-mismatch", refs[0]["issues"])
        self.assertIn("ledger-resource-mismatch", refs[1]["issues"])
        self.assertEqual(refs[2]["resourceState"], "external-unchecked")
        self.assertNotIn("issues", refs[2])
        self.assertIn("referenced-resource-missing", report["pages"][0]["issues"])
        self.assertIn("ledger-resource-mismatch", report["pages"][0]["issues"])
        self.assertEqual(self.snapshot(self.vault), before)

    def test_source_paths_resolve_from_the_citing_page(self):
        wiki = self.vault / "wiki"
        (wiki / "t").mkdir()
        (wiki / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
        for name in ("t/b.md", "c.md"):
            (wiki / name).write_text("---\ntype: Note\n---\n")
        values = ["./b.md", "../c.md", "/c.md", "b.md", "./gone.md", "../../../etc/x"]
        (wiki / "t/a.md").write_text(
            "---\ntype: Note\nsources:\n" + "".join(f"  - resource: {value}\n" for value in values) + "---\n")
        report = MODULE.build_report(self.vault, "2026-06-01")
        page = next(item for item in report["pages"] if item["path"] == "wiki/t/a.md")
        self.assertEqual({ref["resource"]: ref["state"] for ref in page["references"]}, dict(zip(values, [
            "resolved-in-vault", "resolved-in-vault", "resolved-in-vault", "resolved-in-vault",
            "missing", "unsafe-or-unresolved"])))

    def path_vault(self, version):
        wiki = self.vault / "wiki"
        for name in ("c.md", "t/b.md", "t/my file.md", "t/dir/x.md", "t/wiki/inner.md"):
            (wiki / name).parent.mkdir(parents=True, exist_ok=True)
            (wiki / name).write_text("---\ntype: Note\n---\n")
        (wiki / "t/empty").mkdir()
        (self.vault / ".raw/dir").mkdir(parents=True)
        (self.vault / ".raw/capture").write_text("capture")
        (self.root / "outside.md").write_text("outside")
        os.symlink("b.md", wiki / "t/link.md")
        os.symlink(self.root, wiki / "t/linkdir")
        os.mkfifo(wiki / "t/pipe")
        if version:
            (wiki / "index.md").write_text(f'---\nokf_version: "{version}"\n---\n')

    def write_citing(self, name, sources=(), resource=None):
        lines = ["---", "type: Note"]
        if resource is not None:
            lines.append("resource: " + json.dumps(resource))
        if sources:
            lines.append("sources:")
            lines.extend("  - resource: " + json.dumps(value) for value in sources)
        (self.vault / "wiki" / name).write_text("\n".join([*lines, "---", ""]))

    def states(self, name):
        report = MODULE.build_report(self.vault, "2026-06-01")
        page = next(item for item in report["pages"] if item["path"] == "wiki/" + name)
        return {ref["resource"]: ref["state"] for ref in page["references"]}

    def explained(self, name):
        vault = self.vault.resolve()  # as the CLI passes it: no symlinked ancestor
        pages, hashes = MAINTENANCE.scan(vault, include_links=False)
        items = EXPLAIN.explain(vault, {}, pages, dict(hashes), page="wiki/" + name, limit=100)["items"]
        return {item["resource"]: item["state"] for item in items if item["kind"] == "page-source"}

    # From wiki/t/a.md, the same in every bundle version.
    NESTED = {
        "./b.md": RESOLVED, "b.md": RESOLVED, "../c.md": RESOLVED, "/c.md": RESOLVED, "/t/b.md": RESOLVED,
        "./B.md": RESOLVED, "./b.md#section": RESOLVED, "./my%20file.md": RESOLVED, "./b.md?query": MISSING,
        "./gone.md": MISSING, "/gone.md": MISSING, "/etc/passwd": MISSING, "./b.md/": MISSING,
        "./b.md/x.md": MISSING,
        "dir": RESOLVED, "./dir/": RESOLVED, "./empty": RESOLVED, "..": RESOLVED, "/": RESOLVED,
        "wiki/c.md": RESOLVED, "wiki/t/b.md#part": RESOLVED, "wiki/t/my%20file.md": RESOLVED,
        "wiki/t": RESOLVED, "wiki/inner.md": RESOLVED, "wiki/gone.md": MISSING, "wiki/c.md/": MISSING,
        ".raw/capture": RESOLVED, ".raw/dir": RESOLVED, ".raw/gone": MISSING,
        "https://example.test/x": EXTERNAL, "mailto:someone@example.test": EXTERNAL, "//host/path": EXTERNAL,
        "all support tickets from 2025": EXTERNAL, "tickets": EXTERNAL, "#section": "unresolved",
        "../../../etc/x": UNSAFE, "../../outside.md": UNSAFE, "%2e%2e/%2e%2e/outside.md": UNSAFE,
        "../.raw/capture": UNSAFE, "./.hidden": UNSAFE, ".obsidian/app.json": UNSAFE, "./%00": UNSAFE,
        "link.md": UNSAFE, "./link.md": UNSAFE, "linkdir": UNSAFE, "./linkdir/outside.md": UNSAFE,
        "pipe": UNSAFE, "wiki/t/link.md": UNSAFE, "wiki/t/linkdir/outside.md": UNSAFE,
        "wiki/t/pipe": UNSAFE, "wiki/../c.md": UNSAFE, "wiki/%2e%2e/c.md": UNSAFE, ".raw/../wiki/c.md": UNSAFE,
    }
    # Bare values that only resolve from the bundle root (OKF §12.1).
    FALLBACK = ("c.md", "t/b.md")

    def test_path_field_forms_in_each_bundle_version(self):
        for version in ("0.3", "0.2", None):
            with self.subTest(version=version):
                self.setUp()
                self.path_vault(version)
                fallback = MISSING if version == "0.3" else RESOLVED
                expected = {**self.NESTED, **{value: fallback for value in self.FALLBACK}}
                self.write_citing("t/a.md", expected)
                root = {"./c.md": RESOLVED, "c.md": RESOLVED, "/c.md": RESOLVED, "t/b.md": RESOLVED,
                        "./t/b.md": RESOLVED, "wiki/c.md": RESOLVED, "gone.md": MISSING, "../x": UNSAFE}
                self.write_citing("root.md", root)
                before = self.snapshot(self.vault)
                self.assertEqual(self.states("t/a.md"), expected)
                self.assertEqual(self.states("root.md"), root)
                self.assertEqual(self.explained("t/a.md"), expected)
                self.assertEqual(self.explained("root.md"), root)
                self.assertEqual(self.snapshot(self.vault), before)

    def test_top_level_resource_is_a_path_never_a_scope_descriptor(self):
        self.path_vault("0.3")
        cases = {"./b.md": RESOLVED, "./gone.md": MISSING, "tickets": MISSING,
                 "all support tickets": MISSING, "https://example.test/x": EXTERNAL, "./link.md": UNSAFE}
        for index, (value, expected) in enumerate(cases.items()):
            name = f"t/top-{index}.md"
            self.write_citing(name, resource=value)
            with self.subTest(value=value):
                self.assertEqual(self.states(name), {value: expected})
                self.assertEqual(self.explained(name), {value: expected})
        self.write_citing("t/both.md", ["all entries"], resource="tickets")
        both = {"tickets": MISSING, "all entries": EXTERNAL}
        self.assertEqual(self.states("t/both.md"), both)
        self.assertEqual(self.explained("t/both.md"), both)

    def test_path_states_agree_with_link_lint(self):
        values = ["./b.md", "../c.md", "/c.md", "b.md", "c.md", "./B.md", "./my%20file.md", "./b.md#part",
                  "dir", "./dir/", "./gone.md", "../gone.md", "/gone.md", "gone.md", "./b.md?query",
                  "a scope descriptor"]
        for version in ("0.3", "0.2", None):
            with self.subTest(version=version):
                self.setUp()
                self.path_vault(version)
                self.write_citing("t/a.md", values)
                states = self.states("t/a.md")
                report = LINT.lint_vault(self.vault)
                dead = {item["target"] for item in report["dead_links"] if item["source"] == "wiki/t/a.md"}
                fallback = {item["target"] for item in report["fallback_only_paths"]}
                missing = {value for value, state in states.items() if state == MISSING}
                # Lint names dead path fields only for 0.3; earlier bundles stay silent.
                self.assertEqual(dead, missing if version == "0.3" else set())
                self.assertEqual(fallback, set() if version == "0.3" else {"c.md"})
                _, files = LINT.okf_upgrade_pages(self.vault)
                bundle = LINT.BundlePaths(relative for _, relative in files)
                expected = {"edge": RESOLVED, "fallback": RESOLVED, "broken": MISSING, "descriptor": EXTERNAL}
                self.assertEqual(states, {
                    value: expected[bundle.resolve(value, True, "t/a.md", version != "0.3")[0]] for value in values})

    def test_ledger_resources_resolve_from_the_citing_page(self):
        self.path_vault("0.3")
        sources = {value: LEDGER.make_source(value, value.encode(), freshness="current")
                   for value in ("./b.md", "./gone.md", "notes/source.txt", "./link.md")}
        for source in sources.values():
            self.write_record(source)
        (self.vault / "wiki/t/a.md").write_text("---\ntype: Note\nsources:\n" + "".join(
            f"  - id: {source['id']}\n    resource: {value}\n" for value, source in sources.items()) + "---\n")
        report = MODULE.build_report(self.vault, "2026-06-01")
        page = next(item for item in report["pages"] if item["path"] == "wiki/t/a.md")
        self.assertEqual({ref["resource"]: (ref["resourceState"], ref.get("issues", [])) for ref in page["references"]}, {
            "./b.md": (RESOLVED, []),
            "./gone.md": (MISSING, ["referenced-resource-missing"]),
            "notes/source.txt": (MISSING, ["referenced-resource-missing"]),
            "./link.md": (UNSAFE, ["referenced-resource-unsafe-or-unresolved"]),
        })
        self.assertEqual(page["issues"], ["referenced-resource-missing", "referenced-resource-unsafe-or-unresolved"])

    def test_citations_ignore_frontmatter_and_code_but_count_prose_and_definitions(self):
        page = self.vault / "wiki/footnotes.md"
        page.write_text(
            "---\ntype: Note\nexample: '[^frontmatter]'\n---\n"
            "Inline `[^inline]` and ``code `[^double-inline]` `` examples.\n"
            "\\[^escaped] and \\\\[^double-escaped]. A real claim.[^real]\n"
            "```markdown\nExample [^fenced]\n```\n~~~text\n[^tilde]\n~~~\n"
            "    [^indented]\n\n[^defined]: Footnote definition text.\n", encoding="utf-8"
        )
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["pages"][0]["citations"], [
            {"id": "defined", "state": "missing-source-entry"},
            {"id": "double-escaped", "state": "missing-source-entry"},
            {"id": "real", "state": "missing-source-entry"},
        ])
        self.assertIn("missing-citation-source-entry", report["pages"][0]["issues"])

    def test_unclosed_list_fence_does_not_hide_citation_after_list_ends(self):
        page = self.vault / "wiki/unclosed-list-fence.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "- ~~~markdown\n"
            "  [^literal]\n"
            "\n"
            "Real claim.[^real]\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/unclosed-list-fence.md")
        self.assertEqual(item["citations"], expected)
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/unclosed-list-fence.md")
        self.assertEqual(cli_item["citations"], expected)
        self.assertEqual(self.snapshot(self.vault), before)

    def test_emphasis_like_footnote_identifiers_survive_parser_tokenization(self):
        page = self.vault / "wiki/emphasis-like-citation.md"
        page.write_text(
            "---\ntype: Note\n---\nReal claim.[^source-_draft_]\n",
            encoding="utf-8",
        )
        controls = self.vault / "wiki/citation-controls.md"
        controls.write_text(
            "---\ntype: Note\nsources:\n  - id: defined-_draft_\n"
            "    resource: https://example.test/source\n---\n"
            "A claim.[^missing] and [^defined-_draft_].\n"
            "Escaped \\[^escaped-_draft_] and inline `[^code-_draft_]`.\n",
            encoding="utf-8",
        )
        before = self.snapshot(self.vault)
        expected = [{"id": "source-_draft_", "state": "missing-source-entry"}]
        control_expected = [
            {"id": "defined-_draft_", "state": "source-entry-present"},
            {"id": "missing", "state": "missing-source-entry"},
        ]
        report = MODULE.build_report(self.vault, "2026-06-01")
        items = {item["path"]: item for item in report["pages"]}
        self.assertEqual(items["wiki/emphasis-like-citation.md"]["citations"], expected)
        self.assertIn("missing-citation-source-entry", items["wiki/emphasis-like-citation.md"]["issues"])
        self.assertEqual(items["wiki/citation-controls.md"]["citations"], control_expected)
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_items = {item["path"]: item for item in json.loads(result.stdout)["pages"]}
        self.assertEqual(cli_items["wiki/emphasis-like-citation.md"]["citations"], expected)
        self.assertIn("missing-citation-source-entry", cli_items["wiki/emphasis-like-citation.md"]["issues"])
        self.assertEqual(cli_items["wiki/citation-controls.md"]["citations"], control_expected)
        self.assertEqual(self.snapshot(self.vault), before)

    def test_container_footnote_definitions_preserve_original_citation_labels(self):
        pages = (
            ("blockquote-definition", "> [^note]: https://example.test/source\n"),
            ("list-definition", "- [^note]: https://example.test/source\n"),
        )
        expected = [{"id": "note", "state": "source-entry-present"}]
        for name, definition in pages:
            with self.subTest(name=name):
                page = self.vault / "wiki" / f"{name}.md"
                page.write_text(
                    "---\ntype: Note\nsources:\n  - id: note\n"
                    "    resource: https://example.test/source\n---\n"
                    "Claim.[^note]\n\n" + definition,
                    encoding="utf-8",
                )
                before = self.snapshot(self.vault)
                report = MODULE.build_report(self.vault, "2026-06-01")
                item = next(page for page in report["pages"] if page["path"] == f"wiki/{name}.md")
                self.assertEqual(item["citations"], expected)
                self.assertNotIn("missing-citation-source-entry", item["issues"])
                result = self.cli_report()
                self.assertEqual(result.returncode, 0, result.stderr)
                cli_item = next(page for page in json.loads(result.stdout)["pages"]
                                if page["path"] == f"wiki/{name}.md")
                self.assertEqual(cli_item["citations"], expected)
                self.assertNotIn("missing-citation-source-entry", cli_item["issues"])
                self.assertEqual(self.snapshot(self.vault), before)

    def test_unclosed_list_fence_does_not_hide_later_citation(self):
        page = self.vault / "wiki/unclosed-list-fence-no-blank.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "- ~~~markdown\n"
            "  [^literal]\n"
            "\nReal claim.[^real]\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/unclosed-list-fence-no-blank.md")
        self.assertEqual(item["citations"], expected)
        self.assertIn("missing-citation-source-entry", item["issues"])
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/unclosed-list-fence-no-blank.md")
        self.assertEqual(cli_item["citations"], expected)
        self.assertIn("missing-citation-source-entry", cli_item["issues"])
        self.assertEqual(self.snapshot(self.vault), before)

    def test_list_item_fence_example_does_not_hide_later_citation(self):
        page = self.vault / "wiki/list-fence.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "- ~~~markdown\n"
            "  [^literal]\n"
            "  ~~~\n\n"
            "Real claim.[^real]\n",
            encoding="utf-8",
        )
        report = MODULE.build_report(self.vault, "2026-06-01")
        expected = [{"id": "real", "state": "missing-source-entry"}]
        self.assertEqual(report["pages"][0]["citations"], expected)
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["pages"][0]["citations"], expected)

    def test_escaped_backticks_do_not_mask_citations_but_even_backslashes_do(self):
        page = self.vault / "wiki/escaped-backticks.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "Escaped \\` marker. Claim.[^real] Another \\` marker.\n"
            "Even \\\\`[^literal]\\\\` delimiters.\n",
            encoding="utf-8",
        )
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["pages"][0]["citations"], [
            {"id": "real", "state": "missing-source-entry"}
        ])

    def test_inline_code_closing_backslash_does_not_expose_literal_footnote(self):
        page = self.vault / "wiki/closing-backslash.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "Example `[^literal]\\`. Real claim.[^real]\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/closing-backslash.md")
        self.assertEqual(item["citations"], expected)
        self.assertNotIn("literal", {citation["id"] for citation in item["citations"]})
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/closing-backslash.md")
        self.assertEqual(cli_item["citations"], expected)

    def test_unmatched_inline_backticks_do_not_cross_paragraph_boundaries(self):
        page = self.vault / "wiki/separate-paragraphs.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "An unmatched ` marker.\n\nReal claim.[^real]\n\nAnother ` marker.\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/separate-paragraphs.md")
        self.assertEqual(item["citations"], expected)
        self.assertIn("missing-citation-source-entry", item["issues"])
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/separate-paragraphs.md")
        self.assertEqual(cli_item["citations"], expected)
        self.assertIn("missing-citation-source-entry", cli_item["issues"])

    def test_indented_paragraph_continuation_is_prose_not_code(self):
        page = self.vault / "wiki/indented-paragraph.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "A factual paragraph\n"
            "    continues here.[^real]\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/indented-paragraph.md")
        self.assertEqual(item["citations"], expected)
        self.assertIn("missing-citation-source-entry", item["issues"])
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/indented-paragraph.md")
        self.assertEqual(cli_item["citations"], expected)
        self.assertIn("missing-citation-source-entry", cli_item["issues"])

    def test_blockquote_fence_ends_when_its_container_ends(self):
        page = self.vault / "wiki/blockquote-fence-boundary.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "> ~~~markdown\n"
            "> [^literal]\n"
            "\n"
            "Real claim.[^real]\n",
            encoding="utf-8",
        )
        expected = [{"id": "real", "state": "missing-source-entry"}]
        report = MODULE.build_report(self.vault, "2026-06-01")
        item = next(page for page in report["pages"] if page["path"] == "wiki/blockquote-fence-boundary.md")
        self.assertEqual(item["citations"], expected)
        self.assertIn("missing-citation-source-entry", item["issues"])
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_item = next(page for page in json.loads(result.stdout)["pages"]
                        if page["path"] == "wiki/blockquote-fence-boundary.md")
        self.assertEqual(cli_item["citations"], expected)
        self.assertIn("missing-citation-source-entry", cli_item["issues"])

    def test_citation_code_masking_handles_multiline_spans_and_blockquote_fences(self):
        page = self.vault / "wiki/code-examples.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "Example `literal\n[^multiline]` text.\n"
            "> ~~~markdown\n> [^blockquote]\n> ~~~\n",
            encoding="utf-8",
        )
        before = self.snapshot(self.vault)
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["pages"][0]["citations"], [])
        self.assertNotIn("missing-citation-source-entry", report["pages"][0]["issues"])
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["pages"][0]["citations"], [])
        self.assertEqual(self.snapshot(self.vault), before)

    def test_list_item_continuation_is_prose_but_top_level_indented_code_is_not(self):
        page = self.vault / "wiki/list-continuation.md"
        page.write_text(
            "---\ntype: Note\n---\n"
            "1. Item\n\n"
            "    Continued factual claim.[^real]\n"
            "\nOutside the list.\n\n    [^code-example]\n",
            encoding="utf-8",
        )
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["pages"][0]["citations"], [
            {"id": "real", "state": "missing-source-entry"}
        ])
        self.assertIn("missing-citation-source-entry", report["pages"][0]["issues"])

    def test_nonregular_ledger_entries_are_rejected_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("named pipes are unavailable")
        ledger = self.vault / "wiki/meta/evidence"
        ledger.mkdir(parents=True)
        fifo = ledger / "claim-pipe.json"
        os.mkfifo(fifo)
        before = self.snapshot(self.vault)
        result = self.cli_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["ledger"]["state"], "present")
        self.assertEqual(report["ledger"]["invalidCount"], 1)
        self.assertEqual(report["ledger"]["invalidRecords"][0]["path"], fifo.name)
        self.assertEqual(self.snapshot(self.vault), before)

    def test_regular_entry_replaced_with_fifo_before_open_is_rejected(self):
        ledger = self.vault / "wiki/meta/evidence"
        ledger.mkdir(parents=True)
        record = LEDGER.make_claim("claim-race", "A claim")
        path = self.write_record(record)
        original_open = os.open
        replaced = False
        fifo_state = None

        def replace_before_open(name, flags, mode=0o777, *, dir_fd=None):
            nonlocal replaced, fifo_state
            if name == path.name and dir_fd is not None and not replaced:
                os.unlink(name, dir_fd=dir_fd)
                os.mkfifo(path, mode=0o600)  # python.org's macOS 3.12 build has no dir_fd here
                fifo_state = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                replaced = True
                self.assertTrue(flags & getattr(os, "O_NONBLOCK", 0))
            return original_open(name, flags, mode, dir_fd=dir_fd)

        with patch.object(MODULE.os, "open", side_effect=replace_before_open):
            report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertTrue(replaced)
        self.assertEqual(report["ledger"]["invalidCount"], 1)
        after = path.lstat()
        self.assertTrue(stat.S_ISFIFO(after.st_mode))
        self.assertEqual(after.st_mtime_ns, fifo_state.st_mtime_ns)

    def test_malformed_ledgers_are_reported_and_symlink_namespace_is_not_followed(self):
        ledger_dir = self.vault / "wiki/meta/evidence"
        ledger_dir.mkdir(parents=True)
        (ledger_dir / "claim-bad.json").write_text("{}", encoding="utf-8")
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["ledger"]["state"], "present")
        self.assertEqual(report["ledger"]["invalidCount"], 1)
        outside = self.root / "outside"
        outside.mkdir()
        (self.vault / "wiki/meta/evidence").rename(self.vault / "wiki/meta/evidence-real")
        (self.vault / "wiki/meta/evidence").symlink_to(outside, target_is_directory=True)
        report = MODULE.build_report(self.vault, "2026-06-01")
        self.assertEqual(report["ledger"]["state"], "unavailable")
        self.assertIn("symlink", report["ledger"]["error"])


if __name__ == "__main__":
    unittest.main()
