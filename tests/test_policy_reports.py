#!/usr/bin/env python3
"""The x-osb-retrieval policy in the maintenance, review, evidence and change reports."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import evidence_ledger

CLI = ROOT / "scripts/obsidian-second-brain.py"
POLICIES = ("no-recall", "no-search", "withdrawn")
HIDDEN = ("no-search", "withdrawn")
SECRET = "wiki/notes/zzsecretpath.md"
TITLE = "Qqsecrettitle"
WORD = "vvsecretword"
# Enough shared wording and history headings for review suggestions and maintenance findings.
SHARED = "lantern quartz meridian falcon orchard cobalt harbor juniper saddle thimble walnut zephyr"
UPDATES = "".join(f"\n## Update 2020-01-0{day}\n\nEntry.\n" for day in (1, 2, 3))


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        config = self.root / "config.json"
        config.write_text(json.dumps({"vaultPath": str(self.vault), "sync": {"owner": "obsidian-git"}}))
        self.env = {**os.environ, "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "OBSIDIAN_AGENT_CONFIG": str(config), "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)

    def write(self, path, body="", *, policy=None, meta="type: concept"):
        target = self.vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        line = f"x-osb-retrieval: {policy}\n" if policy else ""
        target.write_text(f"---\n{meta}\n{line}---\n{body}\n", encoding="utf-8")
        return hashlib.sha256(target.read_bytes()).hexdigest()

    def secret(self, policy, body="", meta="type: concept", path=SECRET):
        return self.write(path, f"# {TITLE}\n\n{WORD} {body}", policy=policy,
                          meta=f"{meta}\ntitle: {TITLE}\nx-page-id: secret-id")

    def run_cli(self, *args):
        result = subprocess.run([sys.executable, "-B", str(CLI), *args], env=self.env, text=True,
                                capture_output=True)
        return result.returncode, result.stdout + result.stderr

    def call(self, *args, code=0):
        returncode, text = self.run_cli(*args, "--vault", str(self.vault), "--json")
        self.assertEqual(returncode, code, text)
        return json.loads(text), text

    def assert_unnamed(self, text, *extra):
        for needle in ("zzsecretpath", TITLE, WORD, "secret-id", *extra):
            self.assertNotIn(needle, text)

    def record(self, record):
        target = self.vault / "wiki/meta/evidence" / f"{record['id']}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record))
        return record["id"]


class MaintenanceTests(Base):
    def test_findings_of_excluded_pages_and_hub_links_to_them(self):
        self.write("wiki/hub.md", "[[zzsecretpath]] [[visible]]",
                   meta="type: hub\nlast_updated: 2020-01-01\nx-osb-relationships:\n"
                        f"  - {{type: related, target: {SECRET}}}")
        self.write("wiki/visible.md", "Body.", meta="type: concept\nlast_updated: 2019-01-01")
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.secret(policy, UPDATES, "type: concept\nlast_updated: 2021-01-01")
                output, text = self.call("maintenance", "--limit", "100")
                found = {(f["page"], f["code"]) for f in output["findings"]}
                if policy not in HIDDEN:
                    self.assertIn((SECRET, "dated-updates"), found)
                    self.assertIn(("wiki/hub.md", "hub-potentially-stale"), found)
                    self.assertIn(("wiki/hub.md", "relationship-missing-inverse"), found)
                    continue
                # No finding at all: not stale, not missing, not lacking an inverse.
                self.assertEqual(found, set())
                self.assert_unnamed(text)
                named, _ = self.call("maintenance", "--page", SECRET)
                scoped, scoped_text = self.call("maintenance", "--scope", "wiki/notes")
                self.assertEqual(scoped["total"], 0)
                self.assert_unnamed(scoped_text)
                self.assertEqual({f["code"] for f in named["findings"]},
                                 {"dated-updates"} if policy == "no-search" else set())

    def test_unusable_declaration_is_not_named_by_a_refusal(self):
        self.write("wiki/visible.md", "Body.")
        (self.vault / "wiki/notes").mkdir()
        for content in (b"---\nx-osb-retrieval: typo\n...\n---\nbody\n",
                        b"---\nx-osb-retrieval: no-recall\nbad: !!timestamp x\n---\nbody\n",
                        b"---\nx-osb-retrieval: withdrawn\n---\n\xff\xfe\n"):
            with self.subTest(content=content):
                (self.vault / SECRET).write_bytes(content)
                for args in (("maintenance",), ("evidence", "premises"), ("review", "scan"),
                             ("evidence", "neighbors", "--page", "wiki/visible.md")):
                    _, text = self.call(*args)
                    self.assert_unnamed(text)

    def test_policy_change_makes_a_continuation_stale(self):
        self.write("wiki/a.md", UPDATES)
        self.write("wiki/b.md", UPDATES)
        self.secret(None)
        first, _ = self.call("maintenance", "--limit", "1")
        self.secret("withdrawn")
        stale, text = self.call("maintenance", "--limit", "1", "--offset", "1",
                                "--expected-snapshot", first["snapshot"], code=1)
        self.assertIn("stale", stale["error"])
        self.assert_unnamed(text)


class ReviewTests(Base):
    def setUp(self):
        super().setUp()
        # Each visible page has only one topical word in common with the others.
        self.write("wiki/left.md", "# Left\n\ncobalt orchard [[zzsecretpath]] [[anchor]]")
        self.write("wiki/right.md", "# Right\n\ncobalt juniper [[zzsecretpath]] [[anchor]]")
        self.write("wiki/anchor.md", "# Anchor\n\nunrelated prose")

    def test_suggestions_never_use_an_excluded_page(self):
        for policy in HIDDEN:
            with self.subTest(policy=policy):
                self.secret(None, SHARED)
                visible, _ = self.call("review", "scan")
                self.assertIn(SECRET, json.dumps(visible))
                supports = [c["support"] for c in visible["candidates"] if c["kind"] == "relationship"
                            and {r["page"] for r in c["evidence"]} == {"wiki/left.md", "wiki/right.md"}]
                self.assertEqual(supports, [["wiki/anchor.md", SECRET]])
                self.secret(policy, SHARED)
                for extra in ((), ("--kind", "compare"), ("--limit", "100"), ("--page", SECRET)):
                    output, text = self.call("review", "scan", *extra)
                    if extra != ("--page", SECRET):
                        self.assert_unnamed(text)
                    else:
                        self.assertEqual(output["total"], 0)
                    for candidate in output["candidates"]:
                        self.assertNotIn(SECRET, candidate.get("support", []))

    def test_excluded_pages_do_not_influence_ranking_or_counts(self):
        def scans():
            return [self.call("review", "scan", "--limit", "100", *kind)[0] for kind in ((), ("--kind", "compare"))]

        self.write("wiki/twin.md", f"# Twin\n\n{SHARED}")
        self.write("wiki/other.md", f"# Other\n\n{SHARED} extra")
        (self.vault / "wiki/notes").mkdir()
        self.write(SECRET, "placeholder", policy="withdrawn")
        import review_pairs
        baseline = self.usefulness(review_pairs)
        baseline_scans = scans()
        # The excluded page shares every word and links every page: nothing may move.
        self.secret("no-search", SHARED + " [[left]] [[right]] [[twin]] [[other]]")
        for number in range(3):
            self.secret("no-search", SHARED + " cobalt", path=f"wiki/notes/extra-{number}.md",
                        meta="type: concept")
        self.assertEqual(self.usefulness(review_pairs), baseline)
        self.assertEqual(scans(), baseline_scans)

    def test_excluded_pages_are_not_counted_in_term_weights(self):
        def body(shared, unique):
            return f"{shared} " + " ".join(f"{unique}{letter}" for letter in "abc")

        # One rare shared word against two commoner ones: counting more pages reverses their order.
        for path in self.vault.glob("wiki/*.md"):
            path.unlink()
        self.write("wiki/a.md", body("raremarker", "alpha"))
        self.write("wiki/b.md", body("raremarker", "bravo"))
        self.write("wiki/c.md", body("commonone commontwo", "charlie"))
        self.write("wiki/d.md", body("commonone commontwo", "delta"))
        for number in range(6):
            filler = " ".join(f"filler{number}word{index}" for index in range(30))
            self.write(f"wiki/e{number}.md", f"commonone commontwo {filler}")
        import review_pairs
        baseline = self.usefulness(review_pairs)[0]
        self.assertLess(baseline.index(("wiki/a.md", "wiki/b.md")), baseline.index(("wiki/c.md", "wiki/d.md")))
        for number in range(48):
            self.write(f"wiki/hidden/{number}.md", "Body.", policy="no-search")
        self.assertEqual(self.usefulness(review_pairs)[0], baseline)

    def usefulness(self, review_pairs):
        stats = {}
        pairs = review_pairs.pairs(self.vault, stats=stats)
        return [(a["page"], b["page"]) for a, b in pairs], stats

    def test_link_to_an_excluded_page_is_not_resolved_elsewhere(self):
        self.write("wiki/elsewhere.md", "# Elsewhere\n\nquartz", meta="type: concept\naliases: [hidden-name]")
        self.write("wiki/linker.md", "# Linker\n\nquartz [[hidden-name]]")
        self.secret("no-search", meta="type: concept\nalias: hidden-name")
        import review_pairs
        links = {page["page"]: page["links"] for pair in review_pairs.pairs(self.vault) for page in pair}
        # The alias stays ambiguous; it does not silently become a link to the visible page.
        self.assertEqual(links["wiki/linker.md"], set())

    def test_inbox_withholds_items_and_returns_them_with_decisions(self):
        self.secret(None, SHARED)
        self.write("wiki/left.md", f"# Left\n\n{SHARED}")
        self.call("review", "inbox", "scan")
        listed, _ = self.call("review", "inbox", "list")
        items = [i for i in listed["items"] if SECRET in {r["page"] for r in i["candidate"]["evidence"]}]
        self.assertTrue(items)
        identity, evidence = items[0]["candidate"]["id"], items[0]["candidate"]["evidenceHash"]
        self.call("review", "inbox", "dismiss", "--id", identity, "--evidence-hash", evidence,
                  "--comment", "human note about " + WORD)
        state = self.vault / ".vault-meta/lifecycle/review/inbox.json"
        stored = json.loads(state.read_text())["items"][identity]
        before = (self.vault / SECRET).read_bytes()
        for policy in HIDDEN:
            with self.subTest(policy=policy):
                (self.vault / SECRET).write_bytes(before)
                self.secret(policy, SHARED)
                for step in ("before scan", "after scan"):
                    listed, text = self.call("review", "inbox", "list")
                    self.assert_unnamed(text, identity, evidence)
                    self.assertGreaterEqual(listed["withheld"], 1, step)
                    for action in ("accept", "dismiss", "defer", "comment"):
                        refused, text = self.call("review", "inbox", action, "--id", identity,
                                                  "--evidence-hash", evidence, "--comment", "x", code=1)
                        self.assertIn("unknown or stale", refused["error"])
                        self.assert_unnamed(text)
                    self.assertEqual(json.loads(state.read_text())["items"][identity], stored)
                    _, text = self.call("review", "inbox", "scan")
                    self.assert_unnamed(text)
        # Removing the policy restores the bytes, so the item and its decision return without a new scan.
        (self.vault / SECRET).write_bytes(before)
        listed, _ = self.call("review", "inbox", "list")
        self.assertNotIn("withheld", listed)
        item = next(i for i in listed["items"] if i["candidate"]["id"] == identity)
        self.assertEqual((item["decision"], item["stale"], item["active"]), ("dismiss", False, True))

    def test_inbox_withholds_an_item_supported_by_an_excluded_page(self):
        self.secret(None)
        self.call("review", "inbox", "scan")
        listed, _ = self.call("review", "inbox", "list")
        self.assertTrue(any(SECRET in i["candidate"].get("support", []) for i in listed["items"]))
        self.secret("no-search")
        listed, text = self.call("review", "inbox", "list")
        self.assert_unnamed(text)
        self.assertTrue(listed["withheld"])
        self.call("review", "inbox", "scan")
        self.assert_unnamed(self.call("review", "inbox", "list")[1])

    def test_verify_refuses_withdrawn_sources_and_drafts(self):
        draft = self.root / "draft.md"
        draft.write_text("A consolidated draft.\n")
        args = ("review", "verify", "prepare", "--source", SECRET, "--draft", str(draft), "--author", "Alice")
        for policy in ("no-recall", "no-search"):
            self.secret(policy)
            prepared, _ = self.call(*args)
        manifest = self.root / "manifest.json"
        verdict = self.root / "verdict.json"
        manifest.write_text(json.dumps(prepared["manifest"]))
        verdict.write_text(json.dumps({"manifestHash": prepared["manifestHash"], "reviewer": "Bob",
                                       "verdict": "accept", "checks": dict.fromkeys(prepared["checks"], "pass")}))
        check = ("review", "verify", "check", "--manifest", str(manifest), "--verdict", str(verdict))
        self.call(*check)
        self.secret("withdrawn")
        for command in (args, check):
            refused, text = self.call(*command, code=1)
            self.assertIn("withdrawn: a source page", refused["error"])
            self.assert_unnamed(text)
        draft.write_text(f"---\nx-osb-retrieval: withdrawn\n---\n{WORD}\n")
        refused, text = self.call("review", "verify", "prepare", "--source", "wiki/anchor.md",
                                  "--draft", str(draft), "--author", "Alice", code=1)
        self.assertIn("withdrawn: the draft", refused["error"])
        self.assert_unnamed(text)


class EvidenceTests(Base):
    def hub(self, extra=""):
        digest = hashlib.sha256((self.vault / SECRET).read_bytes()).hexdigest()
        self.write("wiki/visible.md", "[[zzsecretpath]]",
                   meta="type: concept\nx-page-id: visible-id\nx-evidence-dependencies:\n"
                        f"  - {{page: {SECRET}, hash: '{'0' * 64}'}}{extra}")
        return digest

    def test_withdrawn_seed_is_refused_and_no_search_seed_allowed(self):
        for policy in POLICIES:
            self.secret(policy)
            for command in ("identity", "impact", "explain", "neighbors", "premises"):
                for selector in (("--page", SECRET), ("--page-id", "secret-id")):
                    with self.subTest(policy=policy, command=command, selector=selector):
                        code, text = self.run_cli("evidence", command, *selector, "--vault", str(self.vault), "--json")
                        if policy == "withdrawn":
                            self.assertEqual(code, 1, text)
                            self.assertIn("withdrawn", json.loads(text)["error"])
                            for needle in (TITLE, WORD):
                                self.assertNotIn(needle, text)
                        else:
                            self.assertEqual(code, 0, text)

    def test_premises_report_the_policy_and_never_missing(self):
        for policy in HIDDEN:
            with self.subTest(policy=policy):
                current = self.secret(policy, meta="type: concept\nstatus: deprecated")
                self.hub()
                output, text = self.call("evidence", "premises", "--page", "wiki/visible.md")
                item = output["items"][0]
                row = (item["reasons"] + item["otherPremises"])[0]
                self.assertEqual((row["page"], row["states"], row["resolution"]), (SECRET, [policy], policy))
                self.assertEqual((row["resolvedPage"], row["currentHash"]), (None, None))
                self.assertEqual(item["reviewNeeded"], policy == "withdrawn")
                self.assertEqual(output["totals"]["states"][policy], 1)
                self.assertEqual(output["totals"]["states"]["missing"], 0)
                for needle in (TITLE, WORD, current, "deprecated page"):
                    self.assertNotIn(needle, text)

    def test_premises_leave_out_an_excluded_declaring_page(self):
        self.write("wiki/base.md", "Body.")
        for policy in HIDDEN:
            with self.subTest(policy=policy):
                self.secret(policy, meta="type: concept\nx-evidence-dependencies:\n  - {page: wiki/absent.md}")
                output, text = self.call("evidence", "premises")
                self.assert_unnamed(text, "wiki/absent.md")
                self.assertEqual((output["items"], output["totals"]["premises"]), ([], 0))
                self.assertTrue(output["policyOmitted"])
        # A premise whose page ID cannot be read is still withdrawn, not missing.
        (self.vault / SECRET).write_text("---\nx-osb-retrieval: typo\n...\n---\n")
        self.write("wiki/base.md", meta="type: concept\nx-evidence-dependencies:\n"
                                        f"  - {{page: {SECRET}, pageId: secret-id}}")
        output, _ = self.call("evidence", "premises")
        self.assertEqual(output["items"][0]["reasons"][0]["states"], ["withdrawn"])

    def test_impact_omits_excluded_dependents_and_does_not_pass_through_them(self):
        self.write("wiki/seed.md", "Body.")
        self.write("wiki/downstream.md", meta="type: concept\nx-evidence-dependencies:\n"
                                             f"  - {{page: {SECRET}}}")
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.secret(policy, meta="type: concept\nx-evidence-dependencies:\n  - {page: wiki/seed.md}")
                output, text = self.call("evidence", "impact", "--page", "wiki/seed.md")
                if policy not in HIDDEN:
                    self.assertEqual([i["page"] for i in output["items"]], [SECRET, "wiki/downstream.md"])
                    self.assertNotIn("policyOmitted", output)
                    continue
                self.assert_unnamed(text)
                self.assertEqual((output["items"], output["truncated"], output["policyOmitted"]), ([], True, True))

    def test_neighbors_omit_excluded_pages_and_do_not_claim_completeness(self):
        claim = self.record(evidence_ledger.make_claim("claim-shared", "A recorded statement."))
        meta = f"type: concept\nclaims: [{claim}]"
        self.write("wiki/seed.md", "[[zzsecretpath]] [[visible]]", meta=meta)
        self.write("wiki/visible.md", "Body.", meta=meta)
        self.write("wiki/behind.md", "Body.")
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.secret(policy, "[[behind]] [[seed]]", meta=meta)
                output, text = self.call("evidence", "neighbors", "--page", "wiki/seed.md", "--depth", "3")
                pages = {i["page"] for i in output["items"]}
                if policy not in HIDDEN:
                    self.assertEqual(pages, {SECRET, "wiki/visible.md", "wiki/behind.md"})
                    continue
                self.assertEqual(pages, {"wiki/visible.md"})
                self.assert_unnamed(text)
                self.assertEqual((output["truncated"], output["policyOmitted"]), (True, True))
                self.assertEqual(output["unresolved"]["link"], {"missing": 0, "ambiguous": 0})
        # An incoming link alone is enough to say something was left out.
        self.write("wiki/seed.md", "Body.")
        output, text = self.call("evidence", "neighbors", "--page", "wiki/seed.md")
        self.assertEqual((output["items"], output["policyOmitted"]), ([], True))
        self.assert_unnamed(text)

    def test_trace_shows_ledger_records_but_no_excluded_page(self):
        source = self.record(evidence_ledger.make_source("urn:example", b"bytes"))
        asset = evidence_ledger.make_asset("asset-one", "root", "file.txt")
        self.record(asset)
        claim = self.record(evidence_ledger.make_claim("claim-one", "A recorded statement.", support=[source]))
        baseline = evidence_ledger.make_baseline(SECRET, "asset-one", [{
            "observationId": "observation-" + "0" * 24, "sourceId": source, "contentHash": "sha256:" + "0" * 64,
            "pageHash": "sha256:" + "1" * 64, "pageBatchId": "batch-1", "reconciledAt": "2025-01-01T00:00:00Z",
            "outcome": "updated"}])
        self.record(baseline)
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.secret(policy, "A recorded statement.", meta=f"type: concept\nclaims: [{claim}]")
                output, text = self.call("evidence", "trace", "--claim", claim)
                self.assertEqual((len(output["passages"]), len(output["reconciliations"])),
                                 (0, 0) if policy in HIDDEN else (1, 1))
                self.assertEqual(output["evidence"][0]["id"], source)
                self.assertEqual(output["claim"]["statement"], "A recorded statement.")
                if policy in HIDDEN:
                    self.assert_unnamed(text)
                    self.assertTrue(output["policyOmitted"])
                report, text = self.call("evidence-report")
                self.assertEqual(SECRET in [p["path"] for p in report["pages"]], policy not in HIDDEN)
                if policy in HIDDEN:
                    self.assert_unnamed(text)
                    self.assertEqual((report["baselines"], report["policyOmitted"]), ([], True))
                    # Counts of ledger records stay: they are not page data.
                    self.assertEqual(report["ledgerSummary"]["baselines"], 1)

    def test_vault_without_policies_has_no_policy_fields(self):
        self.secret(None)
        self.hub()
        for args in (("evidence", "premises"), ("evidence", "neighbors", "--page", "wiki/visible.md"),
                     ("evidence", "impact", "--page", SECRET), ("evidence-report",), ("review", "scan"),
                     ("maintenance",)):
            _, text = self.call(*args)
            for field in ("policyOmitted", "withheld", "no-search", "withdrawn"):
                self.assertNotIn(field, text)


class ChangesTests(Base):
    def test_policy_changes_are_modifications_and_deletions_stay_reported(self):
        for policy in POLICIES:
            with self.subTest(policy=policy):
                self.secret(None)
                self.write("wiki/other.md", "Body.")
                self.call("changes", "create", "--name", policy)
                self.write("wiki/other.md", "Changed.")
                first, _ = self.call("changes", "since", "--name", policy, "--limit", "1")
                self.secret(policy)
                stale, _ = self.call("changes", "since", "--name", policy, "--limit", "1", "--offset", "0",
                                     "--expected-snapshot", first["snapshot"], code=1)
                self.assertIn("stale", stale["error"])
                output, text = self.call("changes", "since", "--name", policy)
                self.assertEqual([(c["kind"], c["page"]) for c in output["changes"]],
                                 [("modified", SECRET), ("modified", "wiki/other.md")])
                for needle in (TITLE, WORD):
                    self.assertNotIn(needle, text)
                (self.vault / SECRET).unlink()
                output, _ = self.call("changes", "since", "--name", policy)
                self.assertIn(("deleted", SECRET), [(c["kind"], c["page"]) for c in output["changes"]])


if __name__ == "__main__":
    unittest.main()
