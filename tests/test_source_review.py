#!/usr/bin/env python3
"""Guided source review: the guide's own commands complete a review, and it never writes, approves or remembers."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source  # noqa: E402

BASELINES = load_source("source_review_test_baselines", str(ROOT / "scripts/source_baselines.py"))
BATCH = load_source("source_review_test_batch", str(ROOT / "scripts/wiki_batch.py"))
PAGE = "---\ntype: note\n---\n# Topic\n\nThe limit is 10.\n"


class SourceReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.vault, self.sources = self.root / "vault", self.root / "my sources"
        (self.vault / "wiki").mkdir(parents=True)
        self.sources.mkdir()
        self.config = self.root / "properties.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        self.page, self.source = self.vault / "wiki/topic.md", self.sources / "report.txt"
        self.page.write_text(PAGE, encoding="utf-8")
        self.source.write_text("Limit: 10\n", encoding="utf-8")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(HOME=str(self.root / "home"), XDG_STATE_HOME=str(self.root / "state"),
                        OBSIDIAN_AGENT_CONFIG=str(self.config), OBSIDIAN_VAULT_PATH="")

    # -- helpers ---------------------------------------------------------------
    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(CLI), *args], env=self.env, cwd=self.root, text=True, capture_output=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def tree(self):
        return {str(path): (path.lstat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
                for base in (self.vault, self.sources) for path in sorted(base.rglob("*"))}

    def guide(self, *extra, locator="report.txt", root="notes", ok=True):
        """Run the guide twice: it must be repeatable and must write nothing."""
        before = self.tree()
        runs = [self.cli("source-review", "--root-id", root, "--source-root", str(self.sources), "--asset-id", "asset-report",
                         "--locator", locator, "--page", "wiki/topic.md", "--json", *extra, ok=ok) for _ in range(2)]
        self.assertEqual(runs[0].stdout, runs[1].stdout)
        self.assertEqual(self.tree(), before)
        report = json.loads(runs[0].stdout)
        for step in report.get("steps", []):
            for argv in [step.get("argv"), *(item["argv"] for item in step.get("batches", []))]:
                if argv:  # it names inspect, recovery and read-only commands, never an apply or an approval
                    self.assertIn(argv[2], {"capture-inspect", "observe-inspect", "batch-inspect", "baseline-inspect", "batch-recover",
                                            "source-check", "source-history", "evidence-report", "batch-rollback"})
                    self.assertNotIn("--plan-hash", argv)
        return report

    def step(self, report, name):
        return next(step for step in report["steps"] if step["name"] == name)

    def states(self, report):
        return {step["name"]: step["state"] for step in report["steps"]}

    def run_step(self, step, *, approve=True, **filled):
        """Do what a person does: fill the printed input, run the printed inspect, then apply its plan hash."""
        kind = "selection" if "selection" in step else "bundle"
        value = json.loads(json.dumps(step[kind]))
        target = value if step["name"] == "observe" else value["operations" if kind == "bundle" else "reconciliations"][0]
        self.assertEqual({key for key, item in target.items() if item is None and key != "expectedHash"}, set(step["fill"]))
        target.update(filled)
        path = self.root / f"{step['name']}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        argv = [str(path) if item in {"SELECTION_FILE", "BUNDLE_FILE"} else item for item in step["argv"][2:]]
        plan = json.loads(self.cli(*argv).stdout)
        if approve:
            argv[0] = argv[0].replace("-inspect", "-apply")
            applied = json.loads(self.cli(*argv, "--plan-hash", plan["planHash"]).stdout)
            self.assertEqual(applied["planHash"], plan["planHash"], "apply names the approved hash")
            return applied
        return plan

    def observe(self, when="2026-01-02T10:00:00Z", **kwargs):
        return self.run_step(self.step(self.guide(), "observe"), observedAt=when, **kwargs)

    def review(self, content=None):
        text = content if content is not None else self.page.read_text(encoding="utf-8")
        return self.run_step(self.step(self.guide(), "page"), content=text)

    def reconcile(self, batch, when="2026-01-02T11:00:00Z"):
        """The reviewer names the batch in which they compared the page with this source."""
        return self.run_step(self.step(self.guide("--page-batch", batch), "baseline"), reconciledAt=when)

    def interrupt(self, bundle, authority):
        """Apply a batch in process and stop after its first published file."""
        plan = BATCH.inspect(self.vault, bundle, self.config, authority)["planHash"]
        save = BATCH._save_journal

        def stop(vault, journal):
            save(vault, journal)
            if any(entry["state"] == "published" for entry in journal["entries"]):
                raise RuntimeError("interrupted")
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(BATCH, "_save_journal", stop), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            BATCH.apply(self.vault, bundle, self.config, plan, authority)

    # -- the whole review ------------------------------------------------------
    def test_its_own_commands_complete_a_review_and_a_new_source_version_reopens_it(self):
        start = self.guide()
        self.assertEqual((start["status"], start["next"]), ("needs-action", "observe"))
        self.assertEqual(self.states(start), {"capture": "available", "observe": "next", "page": "waiting", "baseline": "waiting",
                                              "source-check": "waiting", "source-history": "waiting", "evidence-report": "waiting"})
        self.assertTrue(self.step(start, "capture")["optional"])
        self.observe()
        report = self.guide()
        self.assertEqual((report["next"], self.step(report, "page")["reason"]), ("page", "not-reviewed"))
        first = self.review()["batchId"]  # unchanged text: a no-change receipt
        report = self.guide()  # a batch alone does not say that the page was compared with this source
        self.assertEqual((report["next"], self.states(report)["baseline"]), ("page", "waiting"))
        self.assertEqual(self.step(report, "page")["candidates"], [{"pageBatchId": first, "outcome": "no-change", "recordedFor": []}])
        report = self.guide("--page-batch", first)
        self.assertEqual((report["next"], self.states(report)["page"]), ("baseline", "done"))
        self.assertEqual(self.step(report, "baseline")["selection"]["reconciliations"][0]["pageBatchId"], first)
        self.reconcile(first)
        done = self.guide()
        self.assertEqual((done["status"], done["next"]), ("reconciled", None))
        self.assertIn("does not show that the page is true", done["notice"])
        check = json.loads(self.cli(*self.step(done, "source-check")["argv"][2:]).stdout)
        self.assertTrue(check["complete"])
        self.cli(*self.step(done, "evidence-report")["argv"][2:])

        self.source.write_text("Limit: 20\n", encoding="utf-8")
        changed = self.guide()
        self.assertEqual((changed["next"], self.step(changed, "observe")["reason"]), ("observe", "source-changed"))
        self.observe("2026-02-02T10:00:00Z")
        report = self.guide()  # the earlier batch is shown as recorded for the earlier comparison
        self.assertEqual((report["next"], self.step(report, "page")["reason"]), ("page", "source-changed-since-review"))
        self.assertEqual(len(self.step(report, "page")["candidates"][0]["recordedFor"]), 1)
        second = self.review(PAGE.replace("10", "20"))["batchId"]
        self.assertEqual(self.guide("--page-batch", first, ok=False)["code"], "page-batch-not-usable")  # not the current text
        self.reconcile(second, "2026-02-02T11:00:00Z")
        self.assertEqual(self.guide()["status"], "reconciled")

        # Later versions that need no edit: publishing the same text returns the same batch, which still completes.
        for number in (3, 4):
            self.source.write_text(f"Limit: 20 (edition {number})\n", encoding="utf-8")
            self.observe(f"2026-0{number}-02T10:00:00Z")
            again = self.review()
            self.reconcile(again["batchId"], f"2026-0{number}-02T11:00:00Z")
            self.assertEqual(self.guide()["status"], "reconciled")

        self.page.write_text(PAGE.replace("10", "30"), encoding="utf-8")
        edited = self.guide()
        self.assertEqual((edited["next"], self.step(edited, "page")["reason"]), ("page", "page-changed-since-review"))

    def test_each_step_keeps_its_own_approval(self):
        hashes, extra = [], []
        for step, filled in (("observe", {"observedAt": "2026-01-02T10:00:00Z"}), ("page", {"content": PAGE}),
                             ("baseline", {"reconciledAt": "2026-01-02T11:00:00Z"})):
            plan = self.run_step(self.step(self.guide(*extra), step), approve=False, **filled)
            for earlier in hashes:  # an approval of another step never opens this one
                kind = "--bundle" if step == "page" else "--selection"
                command = {"page": "batch-apply"}.get(step, step + "-apply")
                before = self.tree()
                self.cli(command, kind, str(self.root / f"{step}.json"), "--plan-hash", earlier, "--json", ok=False)
                self.assertEqual({key: value for key, value in self.tree().items() if key.endswith((".md", ".json"))},
                                 {key: value for key, value in before.items() if key.endswith((".md", ".json"))})
            hashes.append(plan["planHash"])
            applied = self.run_step(self.step(self.guide(*extra), step), **filled)
            extra = ["--page-batch", applied["batchId"]] if step == "page" else []
        self.assertEqual(len(set(hashes)), 3)

    # -- rejected and incomplete steps -------------------------------------------
    def test_a_rejected_step_stays_open_and_leaves_nothing(self):
        extra = []
        for name, filled, prepare in (("observe", {"observedAt": "2026-01-02T10:00:00Z"}, self.observe),
                                      ("page", {"content": PAGE + "More.\n"}, self.review),
                                      ("baseline", {"reconciledAt": "2026-01-02T11:00:00Z"}, None)):
            before = self.guide(*extra)
            self.assertEqual(before["next"], name)
            self.run_step(self.step(before, name), approve=False, **filled)  # inspected, then rejected
            self.assertEqual(self.guide(*extra), before)
            if prepare:
                applied = prepare()
                extra = ["--page-batch", applied["batchId"]] if name == "page" else []

    def test_an_interrupted_step_must_be_recovered_first(self):
        bundle = BASELINES.observation_bundle(self.vault, self.sources, {
            "version": 1, "rootId": "notes", "assetId": "asset-report", "locator": "report.txt", "observedAt": "2026-01-02T10:00:00Z"})
        self.interrupt(bundle, "wiki-ledger")
        report = self.guide()
        self.assertEqual((report["status"], report["next"], self.step(report, "recover")["reason"]),
                         ("blocked", "recover", "unfinished-batch"))
        self.assertEqual(self.states(report), {"recover": "blocked"})  # no later step is offered
        self.cli(*self.step(report, "recover")["batches"][0]["argv"][2:])
        self.assertEqual(self.guide()["next"], "page")

    def test_any_unfinished_page_batch_blocks_and_a_conflicting_rollback_is_named(self):
        self.observe()
        other = self.vault / "wiki/other.md"
        self.interrupt({"version": 1, "operations": [{"path": "wiki/other.md", "expectedHash": None, "content": PAGE}]}, "wiki-page")
        batch = self.step(self.guide(), "recover")["batches"][0]
        self.assertEqual(batch["argv"][2], "batch-recover")
        other.write_text(PAGE + "Edited since.\n", encoding="utf-8")
        self.cli("batch-rollback", "--batch-id", batch["batchId"], "--json", ok=False)
        report = self.guide()
        batch = self.step(report, "recover")["batches"][0]
        self.assertEqual((self.states(report), batch["phase"], batch["argv"][2]), ({"recover": "blocked"}, "rollback-conflict", "batch-rollback"))
        other.write_text(PAGE, encoding="utf-8")  # the user resolves the conflict
        self.cli(*batch["argv"][2:])
        self.assertEqual(self.guide()["next"], "page")

    def test_an_interrupted_rollback_is_finished_by_rollback(self):
        original = self.page.read_bytes()
        self.interrupt({"version": 1, "operations": [{"path": "wiki/topic.md", "expectedHash": hashlib.sha256(original).hexdigest(),
                                                      "content": PAGE + "More.\n"}]}, "wiki-page")
        batch = self.step(self.guide(), "recover")["batches"][0]["batchId"]
        save = BATCH._save_journal

        def stop(vault, journal):
            if journal["phase"] == "rolled-back":
                raise RuntimeError("interrupted")
            save(vault, journal)
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(BATCH, "_save_journal", stop), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            BATCH.rollback(self.vault, batch, self.config)
        argv = self.step(self.guide(), "recover")["batches"][0]["argv"]
        self.assertEqual(argv[2], "batch-rollback")
        self.cli(*argv[2:])
        self.assertEqual(self.page.read_bytes(), original)
        self.assertEqual(self.guide()["next"], "observe")

    def test_unreadable_history_or_ledger_stops_the_review(self):
        self.observe()
        journals = self.vault / ".vault-meta/lifecycle/batches"
        broken = journals / "00000000-0000-4000-8000-000000000000.json"
        broken.write_text("{}", encoding="utf-8")
        self.assertEqual(self.states(self.guide()), {"recover": "blocked"})
        broken.unlink()
        record = next((self.vault / "wiki/meta/evidence").glob("asset-*.json"))
        saved = record.read_text(encoding="utf-8")
        record.write_text("{}", encoding="utf-8")
        self.assertEqual(self.states(self.guide()), {"ledger": "blocked"})
        record.write_text(saved, encoding="utf-8")
        for name in (".DS_Store", "stray.md"):  # refused by the write commands too; a report, never a traceback
            stray = record.with_name(name)
            stray.write_text("x", encoding="utf-8")
            step = self.guide()["steps"][0]
            self.assertEqual((step["name"], step["state"]), ("ledger", "blocked"))
            self.assertIn(name, step["detail"])
            stray.unlink()
        record.rename(self.root / "moved.json")
        record.symlink_to(self.root / "moved.json")
        self.assertEqual(self.states(self.guide()), {"ledger": "blocked"})
        record.unlink()
        (self.root / "moved.json").rename(record)
        self.assertEqual(self.guide()["next"], "page")

    def test_several_unused_batches_are_never_chosen_for_the_user(self):
        self.observe()
        first = self.review(PAGE + "Draft.\n")
        second = self.review(PAGE + "Draft.\n")
        self.assertNotEqual(first["batchId"], second["batchId"])
        report = self.guide()
        self.assertEqual({item["pageBatchId"]: item["outcome"] for item in self.step(report, "page")["candidates"]},
                         {first["batchId"]: "updated", second["batchId"]: "no-change"})
        self.assertEqual((report["next"], self.states(report)["baseline"]), ("page", "waiting"))
        self.assertEqual(self.guide("--page-batch", "00000000-0000-4000-8000-000000000000", ok=False)["code"], "page-batch-not-usable")

    def test_a_batch_made_for_an_earlier_version_or_another_source_is_never_assumed(self):
        self.observe()
        self.review()  # compared with the first version; its baseline is skipped
        self.source.write_text("Limit: 20\n", encoding="utf-8")
        self.observe("2026-02-02T10:00:00Z")
        report = self.guide()
        self.assertEqual((report["next"], self.states(report)["baseline"]), ("page", "waiting"))
        self.assertIn("Compare the page with the current source first", self.step(report, "page")["confirm"])

    # -- identity, safety and policy -------------------------------------------
    def test_a_moved_source_needs_an_explicit_decision(self):
        self.observe()
        self.source.rename(self.sources / "renamed.txt")
        self.assertEqual(self.states(self.guide()), {"source": "blocked"})
        self.assertEqual(self.guide()["steps"][0]["reason"], "missing")
        step = self.step(self.guide(locator="renamed.txt"), "observe")
        self.assertEqual((step["state"], step["reason"]), ("next", "locator-moved"))
        self.assertIn("--allow-move", step["argv"])
        self.assertIn("only if the user confirms", step["confirm"])
        self.assertEqual(self.guide(root="other", locator="renamed.txt")["steps"][-1]["reason"], "asset-belongs-to-another-root")

    def test_unsafe_sources_and_binary_files(self):
        self.source.write_bytes(b"\x00\xff" * 10)
        report = self.guide()  # a binary source can be observed but not captured
        self.assertEqual((self.states(report)["capture"], report["next"]), ("available", "observe"))
        self.source.unlink()
        self.source.symlink_to(self.config)
        self.assertEqual(self.guide()["steps"], [{"name": "source", "state": "blocked", "reason": "unsafe-path"}])

    def test_a_new_page_and_refused_input(self):
        self.page.unlink()
        self.observe()
        step = self.step(self.guide(), "page")
        self.assertEqual((step["reason"], step["bundle"]["operations"][0]["expectedHash"]), ("page-missing", None))
        batch = self.review(PAGE)["batchId"]
        self.assertEqual(self.guide("--page-batch", batch)["next"], "baseline")
        self.page.write_text(PAGE.replace("type: note", "type: note\nx-osb-retrieval: withdrawn"), encoding="utf-8")
        refused = self.guide(ok=False)
        self.assertEqual(refused["code"], "page-withdrawn")
        self.assertNotIn("limit is", json.dumps(refused))
        base = ["source-review", "--root-id", "notes", "--source-root", str(self.sources), "--asset-id", "asset-report", "--json"]
        for bad in (["--locator", "../x", "--page", "wiki/topic.md"], ["--locator", "report.txt", "--page", "wiki/index.md"],
                    ["--locator", "report.txt", "--page", "../topic.md"], ["--locator", "report.txt", "--page", "wiki/meta/evidence/x.md"],
                    ["--locator", "report.txt", "--page", "wiki/cafe\u0301.md"], ["--locator", "report.txt"]):
            result = self.cli(*base, *bad, ok=False)
            self.assertEqual(result.returncode, 1)
            self.assertIn("error", json.loads(result.stdout))

    def test_an_existing_page_with_a_decomposed_name_can_be_reviewed(self):
        name = "wiki/cafe\u0301.md"
        (self.vault / name).write_text(PAGE, encoding="utf-8")
        report = json.loads(self.cli("source-review", "--root-id", "notes", "--source-root", str(self.sources), "--asset-id", "asset-report",
                                     "--locator", "report.txt", "--page", name, "--json").stdout)
        self.assertEqual((report["page"], report["next"]), (name, "observe"))

    def test_a_state_layout_disagreement_is_named_instead_of_steps_that_would_refuse(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "sync": {"owner": "external"}}), encoding="utf-8")
        self.assertEqual(self.guide(ok=False)["code"], "state-layout-missing")

    def test_human_output_shows_the_steps_the_input_and_the_approval(self):
        text = self.cli("source-review", "--root-id", "notes", "--source-root", str(self.sources), "--asset-id", "asset-report",
                        "--locator", "report.txt", "--page", "wiki/topic.md").stdout
        for part in ("needs-action", "next        observe", "SELECTION_FILE:", "Fill in observedAt", "After the user approves: observe-apply",
                     "nothing here is approved or applied"):
            self.assertIn(part, text)
        self.assertNotIn("Limit: 10", text)


if __name__ == "__main__":
    unittest.main()
