#!/usr/bin/env python3
"""MCP recall, reports and batch rollback, and the capability matrix, against disposable vaults."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from module_loading import load_source
import evidence_ledger
import test_auto_recall as recall_fixture
import test_policy_reports as policy_fixture

SURFACE = json.loads((ROOT / "scripts/wiki-tools.json").read_text(encoding="utf-8"))
BRIDGE = ROOT / "scripts/pi_wiki_tools.py"


def call(env, operation, params):
    """One bridge call as the launcher makes it."""
    stdin = operation in {"recall", "batch-rollback"}
    encoded = json.dumps(params)
    result = subprocess.run([sys.executable, "-B", str(BRIDGE), operation, *([] if stdin else [encoded])],
                            input=encoded if stdin else None, env=env, text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


class ReportTests(policy_fixture.Base):
    def report(self, kind, ok=True, **params):
        result = call(self.env, "report", {"kind": kind, **params})
        self.assertEqual(result["ok"], ok, result)
        return (result["payload"]["report"] if ok else result), json.dumps(result)

    def test_reports_equal_the_cli(self):
        self.write("wiki/a.md", "[[b]]", meta="type: concept\nx-page-id: page-a")
        self.write("wiki/b.md", policy_fixture.UPDATES)
        self.call("changes", "create", "--name", "start")
        self.write("wiki/c.md", "New.")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        for kind, params, argv in (
                ("maintenance", {"type": "consolidation", "limit": 5}, ["maintenance", "--type", "consolidation", "--limit", "5"]),
                ("evidence-identity", {"page": "wiki/a.md"}, ["evidence", "identity", "--page", "wiki/a.md"]),
                ("evidence-impact", {"pageId": "page-a", "depth": 2}, ["evidence", "impact", "--page-id", "page-a", "--depth", "2", "--limit", "10"]),
                ("evidence-explain", {"page": "wiki/a.md"}, ["evidence", "explain", "--page", "wiki/a.md", "--limit", "10"]),
                ("evidence-neighbors", {"page": "wiki/a.md", "direction": "out", "edgeKinds": ["link", "dependency"]},
                 ["evidence", "neighbors", "--page", "wiki/a.md", "--direction", "out", "--kind", "link", "--kind", "dependency", "--limit", "10"]),
                ("evidence-premises", {}, ["evidence", "premises", "--limit", "10"]),
                ):
            with self.subTest(kind=kind):
                self.assertEqual(self.report(kind)[0] if not params else self.report(kind, **params)[0], self.call(*argv)[0])
        listed = self.call("changes", "list")[0]
        del listed["checkpoints"][0]["pages"]
        self.assertEqual(self.report("checkpoints")[0], listed, "page totals would count the excluded pages")
        changes, _ = self.report("changes", name="start")
        self.assertEqual([(c["kind"], c["page"]) for c in changes["changes"]], [("added", "wiki/c.md")])
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, "reports write nothing")

    def test_changes_leave_out_excluded_and_deleted_paths(self):
        for policy in policy_fixture.POLICIES:
            with self.subTest(policy=policy):
                self.write("wiki/gone.md", "Gone.")
                self.secret(None)
                self.call("changes", "create", "--name", policy)
                self.secret(policy)
                (self.vault / "wiki/gone.md").unlink()
                self.write(f"wiki/{policy}-new.md", "New.")
                output, text = self.report("changes", name=policy)
                pages = [c["page"] for c in output["changes"]]
                self.assertIn(f"wiki/{policy}-new.md", pages)
                self.assertEqual((output["counts"]["deleted"], output["deletedPathsOmitted"]), (1, True))
                self.assertNotIn("gone.md", text)
                self.assertNotIn("pages", output, "page totals would count the excluded pages")
                if policy == "no-recall":
                    self.assertIn(policy_fixture.SECRET, pages)
                    self.assertNotIn("policyOmitted", output)
                else:
                    self.assert_unnamed(text)
                    self.assertTrue(output["policyOmitted"])
                    # A page excluded at the checkpoint and deleted since is counted, never named.
                    (self.vault / policy_fixture.SECRET).unlink()
                    self.assert_unnamed(self.report("changes", name=policy)[1])

    def test_changes_do_not_name_the_old_path_of_an_excluded_page(self):
        def moved(name):
            output, text = self.report("changes", name=name)
            self.assertIn("moved", {c["kind"] for c in output["changes"]}, output)
            return output, text
        for number, before in enumerate((None, "withdrawn")):
            for remains in (True, False):
                with self.subTest(before=before, remains=remains):
                    name, target = f"case-{number}-{int(remains)}", f"wiki/reused-{number}-{int(remains)}.md"
                    self.secret(before)
                    self.call("changes", "create", "--name", name)
                    # The ID moves to a visible page while the old page is excluded or gone.
                    if remains:
                        self.write(policy_fixture.SECRET, "Hidden now.", policy="withdrawn")
                    else:
                        (self.vault / policy_fixture.SECRET).unlink()
                    self.write(target, "Public.", meta="type: concept\nx-page-id: secret-id")
                    self.assertNotIn("zzsecretpath", moved(name)[1])
                    (self.vault / target).unlink()
        # Not even a plain rename: another page may have held these bytes while it was excluded.
        self.write("wiki/plain.md", "Plain.")
        self.call("changes", "create", "--name", "rename")
        (self.vault / "wiki/plain.md").rename(self.vault / "wiki/renamed.md")
        output, text = moved("rename")
        self.assertNotIn("wiki/plain.md", text)
        self.assertTrue(all(c["fromOmitted"] for c in output["changes"] if c["kind"] == "moved"))
        self.assertIn("wiki/plain.md", self.call("changes", "since", "--name", "rename")[1], "the CLI still names it")

    def test_trace_does_not_name_a_page_that_moved_or_was_deleted(self):
        content = b"source"
        source = evidence_ledger.make_source("local:root/a.txt", content)
        asset = evidence_ledger.make_asset("asset-one", "root", "a.txt")
        observation = evidence_ledger.make_observation(asset, source, "2026-01-01T00:00:00Z")
        for record in (source, asset, observation,
                       evidence_ledger.make_claim("claim-one", "A statement.", support=[source["id"]])):
            self.record(record)
        digest = self.secret("withdrawn")
        self.record(evidence_ledger.make_baseline(policy_fixture.SECRET, "asset-one", [{
            "observationId": observation["id"], "sourceId": source["id"], "contentHash": source["contentHash"],
            "pageHash": f"sha256:{digest}", "pageBatchId": "batch-1", "reconciledAt": "2026-01-02T00:00:00Z", "outcome": "updated"}]))
        page = self.vault / policy_fixture.SECRET
        for step in ("live", "moved", "deleted"):
            with self.subTest(step=step):
                if step == "moved":
                    page = page.rename(self.vault / "wiki/elsewhere.md")
                elif step == "deleted":
                    page.unlink()
                output, text = self.report("evidence-trace", claim="claim-one")
                self.assertEqual((output["reconciliations"], output["policyOmitted"]), ([], True))
                self.assert_unnamed(text)
        self.assertIn("zzsecretpath", self.call("evidence", "trace", "--claim", "claim-one")[1], "the CLI is unchanged")

    def test_a_stray_ledger_file_is_not_named(self):
        self.write("wiki/a.md", "A.")
        self.secret("withdrawn", path="wiki/meta/evidence/zzsecretpath.md")
        refused, text = self.report("evidence-premises", ok=False)
        self.assertEqual(refused["code"], "report-refused")
        self.assert_unnamed(text)

    def test_a_refused_scan_does_not_name_the_page(self):
        self.write("wiki/a.md", "A.")
        self.call("changes", "create", "--name", "start")
        self.secret("withdrawn", "x" * 300_000)
        for kind, params in (("changes", {"name": "start"}), ("maintenance", {}), ("evidence-premises", {})):
            with self.subTest(kind=kind):
                refused, text = self.report(kind, ok=False, **params)
                self.assertEqual(refused["code"], "report-refused")
                self.assert_unnamed(text)
        self.assertIn(policy_fixture.SECRET, self.call("changes", "since", "--name", "start", code=1)[1], "the CLI still names it")

    def test_other_reports_keep_the_policy(self):
        self.write("wiki/visible.md", "[[zzsecretpath]]")
        for policy in policy_fixture.HIDDEN:
            self.secret(policy, policy_fixture.UPDATES)
            for kind in ("maintenance", "evidence-premises"):
                with self.subTest(policy=policy, kind=kind):
                    self.assert_unnamed(self.report(kind)[1])
        refused, _ = self.report("evidence-explain", ok=False, page=policy_fixture.SECRET)
        self.assertIn("withdrawn", refused["message"])

    def test_parameters_are_checked_per_kind(self):
        self.write("wiki/a.md", "A.")
        for params in ({}, {"kind": "create"}, {"kind": "changes delete"}, {"kind": "maintenance", "name": "x"},
                       {"kind": "checkpoints", "limit": 1}, {"kind": "maintenance", "limit": "5"},
                       {"kind": "maintenance", "type": "bogus"}, {"kind": "evidence-trace"},
                       {"kind": "evidence-neighbors", "edgeKinds": []}, {"kind": "maintenance", "config": "/x"}):
            with self.subTest(params=params):
                result = call(self.env, "report", params)
                self.assertEqual((result["ok"], result["code"]), (False, "invalid-request"), result)
        # Refused by the report command itself, and a leading dash is a value, never an option.
        for params in ({"kind": "maintenance", "limit": 101}, {"kind": "changes", "name": "missing"},
                       {"kind": "evidence-identity", "page": "--config=/x"}):
            with self.subTest(params=params):
                self.assertEqual(call(self.env, "report", params)["code"], "report-refused")


class RecallTests(recall_fixture.AutoRecallTests):
    # Only the fixture is reused; the inherited cases run in tests/test_auto_recall.py.
    def test_recall_on_request_equals_the_hook_and_works_while_the_hook_is_off(self):
        hook = json.loads(subprocess.run(
            ["bash", str(recall_fixture.HOOK), "recall"], input=json.dumps({"prompt": recall_fixture.QUERY, "cwd": str(self.root)}),
            env=self.env, text=True, capture_output=True, check=True).stdout)["hookSpecificOutput"]["additionalContext"]
        before = recall_fixture.tree_snapshot(self.vault)
        result = call(self.env, "recall", {"prompt": recall_fixture.QUERY})
        self.assertEqual(result["payload"], {"recall": hook.rstrip("\n"), "status": "completed"})
        self.write_config({"enabled": False, "maxResults": 5})
        self.assertEqual(call(self.env, "recall", {"prompt": recall_fixture.QUERY})["payload"], result["payload"])
        self.assertEqual(recall_fixture.tree_snapshot(self.vault), before)

    def test_no_recall_pages_stale_index_and_invalid_input(self):
        for number in range(5):
            path = self.vault / f"wiki/gateway-{number}.md"
            path.write_text(path.read_text().replace("type: note", "type: note\nx-osb-retrieval: no-recall"), encoding="utf-8")
        self.assertIsNone(call(self.env, "recall", {"prompt": recall_fixture.QUERY})["payload"]["recall"], "stale index")
        self.build_index()
        self.assertIsNone(call(self.env, "recall", {"prompt": recall_fixture.QUERY})["payload"]["recall"], "no-recall pages")
        self.write_config({"enabled": True, "maxResults": 999})
        self.assertEqual(call(self.env, "recall", {"prompt": "x"})["code"], "invalid-config")
        for params in ({}, {"prompt": " "}, {"prompt": "x" * 4001}, {"prompt": "x", "limit": 1}):
            self.assertEqual(call(self.env, "recall", params)["code"], "invalid-request")


for name in dir(recall_fixture.AutoRecallTests):
    if name.startswith("test_") and name not in vars(RecallTests):
        setattr(RecallTests, name, None)


class RollbackTests(policy_fixture.Base):
    def test_only_wiki_page_batches_and_the_deadline_marker(self):
        """The authority check, and the marker that lifts the launcher's deadline once the writer lock is held."""
        batch = load_source("mcp_parity_batch", str(ROOT / "scripts/wiki_batch.py"))
        config = Path(self.env["OBSIDIAN_AGENT_CONFIG"])
        bundle = {"version": 1, "operations": [{"path": ".raw/agent-captures/ref.txt", "expectedHash": None, "content": "payload\n"}]}
        with mock.patch.dict(os.environ, self.env, clear=True):
            plan = batch.inspect(self.vault, bundle, config, "source-capture")["planHash"]
            with self.assertRaises(OSError):
                batch.apply(self.vault, bundle, config, plan, "source-capture", on_persisted=mock.Mock(side_effect=OSError("stop")))
            capture = batch.batch_for_plan(self.vault, plan, authority="source-capture")
        self.assertEqual(call(self.env, "batch-rollback", {"batchId": capture})["code"], "authority-cli-only")
        self.assertEqual(call(self.env, "batch-rollback", {"planHash": plan})["code"], "batch-refused")
        for params, expected in (({"batchId": capture}, False), ({"planHash": self.interrupted()}, True)):
            result = subprocess.run([sys.executable, "-B", str(BRIDGE), "batch-rollback"], input=json.dumps(params), env=self.env,
                                    text=True, capture_output=True, check=True)
            self.assertEqual("osb-journal-persisted" in result.stderr, expected, result.stdout)

    def interrupted(self):
        """An apply of two pages that stopped after publishing the first."""
        batch = load_source("mcp_parity_batch", str(ROOT / "scripts/wiki_batch.py"))
        config = Path(self.env["OBSIDIAN_AGENT_CONFIG"])
        old = self.write("wiki/one.md", "Old.")
        content = "---\ntype: concept\n---\nApproved.\n"
        bundle = {"version": 1, "operations": [{"path": "wiki/one.md", "expectedHash": old, "content": content},
                                               {"path": "wiki/two.md", "expectedHash": None, "content": content}]}
        save = batch._save_journal

        def stop(vault, journal):
            save(vault, journal)
            if [entry["state"] for entry in journal["entries"]] == ["published", "pending"]:
                raise OSError("interrupted")
        with mock.patch.dict(os.environ, self.env, clear=True):
            plan = batch.inspect(self.vault, bundle, config)["planHash"]
            with mock.patch.object(batch, "_save_journal", stop), self.assertRaises(OSError):
                batch.apply(self.vault, bundle, config, plan)
        return plan

    def test_restores_pages_of_an_apply_that_stopped_while_writing(self):
        plan = self.interrupted()
        self.assertIn("Approved.", (self.vault / "wiki/one.md").read_text())
        result = call(self.env, "batch-rollback", {"planHash": plan})
        self.assertEqual((result["ok"], result["payload"]["phase"]), (True, "rolled-back"), result)
        self.assertIn("Old.", (self.vault / "wiki/one.md").read_text())
        self.assertFalse((self.vault / "wiki/two.md").exists())
        self.assertEqual(call(self.env, "batch-rollback", {"planHash": plan}), result, "a repeated rollback is a no-op")
        self.assertFalse(call(self.env, "batch-rollback", {"planHash": "0" * 64})["ok"])

    def test_a_later_edit_is_kept_and_reported(self):
        plan = self.interrupted()
        self.write("wiki/one.md", "Edited by the user.")
        result = call(self.env, "batch-rollback", {"planHash": plan})
        self.assertEqual((result["ok"], result["code"], result["payload"]["conflicts"]), (False, "rollback-conflict", ["wiki/one.md"]))
        self.assertIn("Edited by the user.", (self.vault / "wiki/one.md").read_text())


class MatrixTests(unittest.TestCase):
    def test_every_cli_command_is_a_tool_or_has_a_reason(self):
        source = (ROOT / "scripts/obsidian-second-brain.py").read_text(encoding="utf-8")
        choices = re.search(r'add_argument\("command", choices=\((.*?)\)\)', source)[1]
        commands = set(re.findall(r'"([a-z-]+)"', choices)) | set(re.findall(r'sys\.argv\[1:2\] == \["([a-z-]+)"\]', source))
        # `changes` mixes reports with commands that write, so its subcommands are listed one by one.
        changes = load_source("mcp_parity_changes", str(ROOT / "scripts/wiki_changes.py"))
        actions = [action for action in changes._parser()._actions if action.choices]
        commands = commands - {"changes"} | {f"changes {name}" for name in actions[0].choices}
        listed = [command for tool in SURFACE["tools"] for command in tool["cli"]]
        listed += [command for entry in SURFACE["cliOnly"] for command in entry["commands"]]
        self.assertEqual(len(listed), len(set(listed)), "a command is listed twice")
        self.assertEqual(set(listed), commands)

    def test_published_matrix_matches_the_tool_list(self):
        text = (ROOT / "docs/capabilities.md").read_text(encoding="utf-8")
        rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("| `")]
        where = {"read": "always", "recall": "`all` or `recall`", "reports": "`reports`", "batch": "`all`"}
        expected = [[f"`{tool['name']}`", ", ".join(f"`{c}`" for c in tool["cli"]) or "none", where[tool["group"]],
                     "yes" if tool["group"] == "read" else "no"] for tool in SURFACE["tools"]]
        expected += [[", ".join(f"`{c}`" for c in entry["commands"]), entry["reason"]] for entry in SURFACE["cliOnly"]]
        self.assertEqual(rows, expected)


if __name__ == "__main__":
    unittest.main()
