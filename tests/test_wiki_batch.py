from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import stat
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
MODULE = load_source(
    "wiki_batch_test", str(ROOT / "scripts/wiki_batch.py")
)
INDEX = load_source("wiki_batch_test_index", str(ROOT / "scripts/bm25-index.py"))
EVIDENCE = load_source("wiki_batch_test_evidence", str(ROOT / "scripts/evidence_ledger.py"))
CLI = ROOT / "scripts/obsidian-second-brain.py"
PAGE_A = "---\ntype: note\n---\n\n# Alpha\n"
PAGE_B = "---\ntype: note\n---\n\n# Beta\n"


class WikiBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.config = Path(self.temp.name) / "properties.json"

    @staticmethod
    def bundle(*operations):
        return {"version": 1, "operations": list(operations)}

    @staticmethod
    def operation(path="wiki/alpha.md", content=PAGE_A, expected=None):
        return {"path": path, "expectedHash": expected, "content": content}

    def inspect(self, bundle, authority="wiki-page"):
        return MODULE.inspect(self.vault, bundle, self.config, authority)

    def vault_snapshot(self):
        result = {}
        for path in [self.vault, *self.vault.rglob("*")]:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                content = path.read_bytes()
            elif stat.S_ISLNK(info.st_mode):
                content = path.readlink().as_posix()
            else:
                content = None
            result[path.relative_to(self.vault).as_posix() if path != self.vault else "."] = (
                info.st_mode, info.st_mtime_ns, content)
        return result

    def test_withdrawn_page_is_not_disclosed_by_hash_mismatch_or_review_diff(self):
        target = self.vault / "wiki/alpha.md"
        for policy, hidden in (("withdrawn", True), ("typo", True), ("no-search", False)):
            old = f"---\ntype: note\nx-osb-retrieval: {policy}\n---\n\n# Secretword\n"
            target.write_text(old)
            actual = MODULE.sha(old.encode())
            with self.subTest(policy=policy):
                with self.assertRaisesRegex(MODULE.BatchError, "target precondition mismatch") as caught:
                    self.inspect(self.bundle(self.operation(expected="0" * 64)))
                self.assertEqual(actual in str(caught.exception), not hidden)
                bundle = self.bundle(self.operation(expected=actual))
                summary = MODULE.review(self.vault, bundle, self.config)
                item = summary["operations"][0]
                self.assertEqual("Secretword" in json.dumps(summary), not hidden)
                self.assertEqual((item["diffTruncated"], item.get("withdrawn", False)), (hidden, hidden))
                self.assertEqual(summary["planHash"], self.inspect(bundle)["planHash"])

    def test_terminal_receipt_replaces_payload_only_after_success(self):
        old = PAGE_A + "removed-private-marker\n"
        new = PAGE_B + "replacement-private-marker\n"
        target = self.vault / "wiki/alpha.md"
        target.write_text(old)
        bundle = self.bundle(self.operation(content=new, expected=MODULE.sha(old.encode())))
        plan = self.inspect(bundle)["planHash"]
        save = MODULE.LIFECYCLE.atomic_json
        def interrupt(path, data):
            if data.get("phase") == "complete":
                raise OSError("receipt interrupted")
            save(path, data)
        with mock.patch.object(MODULE.LIFECYCLE, "atomic_json", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            MODULE.apply(self.vault, bundle, self.config, plan)
        path = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        pending = json.loads(path.read_bytes())
        self.assertEqual(MODULE._journal_preimages(pending)["wiki/alpha.md"], old.encode())
        self.assertEqual(pending["bundle"], bundle)
        MODULE.recover(self.vault, path.stem, self.config)
        raw = path.read_bytes()
        receipt = json.loads(raw)
        self.assertNotIn("bundle", receipt)
        self.assertNotIn("beforeContent", receipt["entries"][0])
        self.assertNotIn(b"private-marker", raw)
        self.assertNotIn(pending["entries"][0]["beforeContent"].encode(), raw)
        self.assertTrue(MODULE.recover(self.vault, path.stem, self.config)["noop"])
        self.assertTrue(MODULE.apply(self.vault, bundle, self.config, plan)["noop"])
        self.assertEqual(path.read_bytes(), raw)
        receipt["entries"][0]["afterHash"] = "0" * 64
        path.write_text(json.dumps(receipt))
        with self.assertRaises(MODULE.BatchError):
            MODULE._load_journal(self.vault.resolve(), path.stem)

    def test_legacy_completed_journal_replays_without_migration(self):
        bundle = self.bundle(self.operation(".raw/agent-captures/legacy.txt", "legacy payload"))
        plan = self.inspect(bundle, "source-capture")["planHash"]
        # Write the original v1 terminal representation, including its full bundle.
        with mock.patch.object(MODULE, "_receipt", side_effect=lambda journal: journal):
            result = MODULE.apply(self.vault, bundle, self.config, plan, "source-capture")
        path = self.vault / ".vault-meta/lifecycle/batches" / (result["batchId"] + ".json")
        before = path.read_bytes()
        self.assertEqual(json.loads(before)["bundle"], bundle)
        self.assertTrue(MODULE.recover(self.vault, result["batchId"], self.config)["noop"])
        self.assertTrue(MODULE.apply(self.vault, bundle, self.config, plan, "source-capture")["noop"])
        other = self.bundle(self.operation(".raw/agent-captures/new.txt", "new payload"))
        MODULE.apply(self.vault, other, self.config, self.inspect(other, "source-capture")["planHash"], "source-capture")
        self.assertEqual(len(MODULE.source_capture_history(self.vault)), 2)
        self.assertEqual(path.read_bytes(), before)

    def test_rollback_receipt_discards_unpublished_content(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)["planHash"]
        with self.assertRaisesRegex(OSError, "interrupted"):
            MODULE.apply(self.vault, bundle, self.config, plan, on_persisted=mock.Mock(side_effect=OSError("interrupted")))
        path = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        MODULE.rollback(self.vault, path.stem, self.config)
        receipt = json.loads(path.read_bytes())
        self.assertEqual(receipt["phase"], "rolled-back")
        self.assertNotIn("bundle", receipt)
        self.assertNotIn("beforeContent", receipt["entries"][0])
        self.assertTrue(MODULE.rollback(self.vault, path.stem, self.config)["rolledBack"])
        with self.assertRaisesRegex(MODULE.BatchError, "rollback"):
            MODULE.recover(self.vault, path.stem, self.config)

    def test_unicode_identity_and_new_names(self):
        nfd = "cafe\u0301"
        nfc = "caf\u00e9"
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation(f"wiki/{nfc}.md"), self.operation(f"wiki/{nfd}.md")))
        for path in (f"wiki/{nfd}.md", "wiki/invalid\x01.md", f"wiki/new/{nfd}/a.md"):
            with self.subTest(path=path), self.assertRaises(MODULE.BatchError):
                self.inspect(self.bundle(self.operation(path)))
        existing = self.vault / "wiki" / (nfd + ".md")
        existing.write_text(PAGE_A)
        spelling = next(p.name for p in (self.vault / "wiki").iterdir())
        self.inspect(self.bundle(self.operation("wiki/" + spelling, PAGE_B, MODULE.sha(PAGE_A.encode()))))
        alternate = nfc + ".md" if spelling != nfc + ".md" else nfd + ".md"
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation("wiki/" + alternate, PAGE_B, MODULE.sha(PAGE_A.encode()))))

    def test_legacy_unicode_journal_visible_and_mutation_refused(self):
        bundle = self.bundle(self.operation(".raw/agent-captures/a.txt", "a"),
                             self.operation(".raw/agent-captures/b.txt", "b"))
        plan = self.inspect(bundle, "source-capture")
        save = MODULE._save_journal
        def stop(vault, journal):
            save(vault, journal)
            raise OSError("interrupted")
        with mock.patch.object(MODULE, "_save_journal", stop), self.assertRaises(OSError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"], "source-capture")
        file = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        journal = json.loads(file.read_text())
        for op, entry, name in zip(journal["bundle"]["operations"], journal["entries"], ("café.txt", "cafe\u0301.txt")):
            op["path"] = entry["path"] = ".raw/agent-captures/" + name
        plan_data = {key: journal[key] for key in ("version", "vault", "config", "authority", "bundle")}
        plan_data["contentHash"] = MODULE.sha(MODULE.canonical_json(journal["bundle"]["operations"]))
        journal["planHash"] = MODULE.sha(MODULE.canonical_json(plan_data))
        file.write_text(json.dumps(journal))
        before = file.read_bytes()
        status = MODULE.batch_status(self.vault)
        self.assertEqual((status["unfinishedCount"], status["unreadable"]), (1, 0))
        self.assertEqual(MODULE._load_journal(self.vault.resolve(), journal["batchId"]), journal)
        for action in (MODULE.recover, MODULE.rollback):
            with self.assertRaisesRegex(MODULE.BatchError, "colliding"):
                action(self.vault, journal["batchId"], self.config)
            self.assertEqual(file.read_bytes(), before)
        unrelated = self.bundle(self.operation(".raw/agent-captures/unrelated.txt", "ok"))
        preview = self.inspect(unrelated, "source-capture")
        self.assertEqual(MODULE.apply(self.vault, unrelated, self.config, preview["planHash"], "source-capture")["phase"], "complete")

    def test_first_capture_holds_lock_through_journal_save(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        attempted = threading.Event()
        done = threading.Event()
        errors = []
        args = argparse.Namespace(vault=str(self.vault), cwd=str(self.vault), path=str(self.vault / "wiki/other.md"), owner="foreign", tool="write")
        def foreign():
            attempted.set()
            try:
                MODULE.LIFECYCLE.capture(args)
            except MODULE.LIFECYCLE.LifecycleError as exc:
                errors.append(str(exc))
            finally:
                done.set()
        save = MODULE._save_journal
        threads = []
        def race(vault, journal):
            save(vault, journal)
            if not threads:
                thread = threading.Thread(target=foreign)
                threads.append(thread)
                thread.start()
                self.assertTrue(attempted.wait(2))
                self.assertFalse(done.wait(0.1))
        with mock.patch.object(MODULE, "_save_journal", race):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        threads[0].join(3)
        self.assertTrue(done.is_set())
        self.assertTrue(errors and "another writer" in errors[0])

    def test_rollback_clears_unacknowledged_first_capture(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        with mock.patch.object(MODULE, "_publish", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        journal = json.loads(next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
        self.assertFalse(journal["entries"][0]["captured"])
        self.assertEqual(MODULE.rollback(self.vault, journal["batchId"], self.config)["phase"], "rolled-back")
        _, state, _ = MODULE.LIFECYCLE.layout(self.vault.resolve(), False)
        self.assertFalse(MODULE.LIFECYCLE.load_state(state, self.vault.resolve())["pending"])

    @unittest.skipUnless(sys.platform == "darwin", "Darwin extended ACL fixture")
    def test_inherited_acl_refused_before_staging_content(self):
        parent = self.vault / "wiki"
        result = subprocess.run(["chmod", "+a", "everyone allow list,search,file_inherit,directory_inherit", str(parent)],
                                capture_output=True, text=True)
        if result.returncode:
            if "not supported" in result.stderr.lower():
                self.skipTest("fixture filesystem does not support inheritable ACLs: " + result.stderr.strip())
            self.fail("cannot set fixture ACL: " + result.stderr.strip())
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with self.assertRaisesRegex(MODULE.BatchError, "extended ACL"):
            with MODULE._private_stage(fd, "00000000-0000-0000-0000-000000000000"):
                self.fail("unsafe stage was yielded")
        self.assertEqual(list(parent.glob(".batch-stage-*")), [])

    def test_unknown_stage_acl_inspection_error_fails_closed(self):
        class Function:
            def __init__(self, result):
                self.result = result
            def __call__(self, *args):
                return self.result
        libc = type("Libc", (), {"acl_get_fd_np": Function(None), "acl_get_entry": Function(-1),
                                 "acl_free": Function(0)})()
        with mock.patch.object(MODULE.sys, "platform", "darwin"), \
             mock.patch.object(MODULE.ctypes, "CDLL", return_value=libc), \
             self.assertRaisesRegex(MODULE.BatchError, "cannot inspect"):
            MODULE._require_private_stage_acl(123)

    def test_existing_update_and_rollback_stage_privately_through_publication(self):
        target = self.vault / "wiki/old.md"
        target.write_text(PAGE_A)
        target.chmod(0o666)
        bundle = self.bundle(self.operation("wiki/old.md", PAGE_B, MODULE.sha(PAGE_A.encode())))
        plan = self.inspect(bundle)
        original_open, original_replace, save = MODULE.os.fdopen, MODULE.os.replace, MODULE._save_journal
        writes, publications = [], []

        def fdopen(fd, mode, *args, **kwargs):
            if mode == "wb":
                writes.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return original_open(fd, mode, *args, **kwargs)

        def replace(src, dst, *args, **kwargs):
            if src == "content":
                stage = kwargs["src_dir_fd"]
                self.assertEqual(stat.S_IMODE(os.fstat(stage).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(src, dir_fd=stage).st_mode), 0o666)
                fd = os.open(src, os.O_RDONLY, dir_fd=stage)
                try:
                    publications.append(os.read(fd, 4096))
                finally:
                    os.close(fd)
            return original_replace(src, dst, *args, **kwargs)

        def interrupt(vault, journal):
            if journal["entries"][0]["state"] == "published":
                raise OSError("stop before acknowledgement")
            return save(vault, journal)

        with mock.patch.object(MODULE.os, "fdopen", fdopen), mock.patch.object(MODULE.os, "replace", replace):
            with mock.patch.object(MODULE, "_save_journal", interrupt), self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
            journal = json.loads(next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
            self.assertEqual(MODULE.rollback(self.vault, journal["batchId"], self.config)["phase"], "rolled-back")
        self.assertEqual(writes, [0o600, 0o600])
        self.assertEqual(publications, [PAGE_B.encode(), PAGE_A.encode()])
        self.assertEqual(target.read_text(), PAGE_A)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o666)
        self.assertEqual(list(target.parent.glob(".batch-stage-*")), [])

    def test_recovery_and_rollback_remove_private_remnants_without_following_links(self):
        for action in (MODULE.recover, MODULE.rollback):
            with self.subTest(action=action.__name__), tempfile.TemporaryDirectory() as temp:
                vault = Path(temp) / "vault"
                (vault / "wiki").mkdir(parents=True)
                config = Path(temp) / "properties.json"
                bundle = self.bundle(self.operation())
                plan = MODULE.inspect(vault, bundle, config, "wiki-page")
                with mock.patch.object(MODULE, "_publish", side_effect=OSError("stop")), self.assertRaises(OSError):
                    MODULE.apply(vault, bundle, config, plan["planHash"])
                journal = json.loads(next((vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
                stage = vault / "wiki" / f".batch-stage-{journal['batchId']}-{'a' * 32}"
                stage.mkdir(mode=0o700)
                outside = Path(temp) / "outside"
                outside.write_text("keep")
                (stage / "content").symlink_to(outside)
                action(vault, journal["batchId"], config)
                self.assertFalse(stage.exists())
                self.assertEqual(outside.read_text(), "keep")

    def test_process_stop_after_replace_recovers_and_cleans_stage(self):
        for action in (MODULE.recover, MODULE.rollback):
            with self.subTest(action=action.__name__), tempfile.TemporaryDirectory() as temp:
                vault = Path(temp) / "vault"
                (vault / "wiki").mkdir(parents=True)
                target = vault / "wiki/old.md"
                target.write_text(PAGE_A)
                target.chmod(0o666)
                config = Path(temp) / "properties.json"
                bundle = self.bundle(self.operation("wiki/old.md", PAGE_B, MODULE.sha(PAGE_A.encode())))
                plan = MODULE.inspect(vault, bundle, config, "wiki-page")
                script = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
import wiki_batch
replace = os.replace
def stop(src, dst, *args, **kwargs):
    result = replace(src, dst, *args, **kwargs)
    if src == 'content':
        os._exit(73)
    return result
os.replace = stop
wiki_batch.apply(__import__('pathlib').Path(sys.argv[2]), json.loads(sys.argv[4]),
                 __import__('pathlib').Path(sys.argv[3]), sys.argv[5])
"""
                result = subprocess.run([sys.executable, "-c", script, str(ROOT / "scripts"), str(vault),
                                         str(config), json.dumps(bundle), plan["planHash"]],
                                        env=dict(os.environ, HOME=temp, OBSIDIAN_AGENT_CONFIG=str(config)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.assertEqual(target.read_text(), PAGE_B)
                self.assertEqual(len(list(target.parent.glob(".batch-stage-*"))), 1)
                journal = json.loads(next((vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
                action(vault, journal["batchId"], config)
                self.assertEqual(target.read_text(), PAGE_B if action == MODULE.recover else PAGE_A)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o666)
                self.assertEqual(list(target.parent.glob(".batch-stage-*")), [])

    def test_cli_malformed_lifecycle_preflight_is_json_without_journal(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        bundle_path = Path(self.temp.name) / "bundle.json"
        bundle_path.write_text(json.dumps(bundle))
        life = self.vault / ".vault-meta/lifecycle"
        life.mkdir(parents=True)
        (life / "state.json").write_text('{"version":1,"vault":"wrong"}')
        env = dict(os.environ, HOME=self.temp.name, OBSIDIAN_AGENT_CONFIG=str(self.config))
        result = subprocess.run([sys.executable, str(CLI), "batch-apply", "--vault", str(self.vault),
                                 "--config", str(self.config), "--bundle", str(bundle_path),
                                 "--plan-hash", plan["planHash"], "--json"], env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error", json.loads(result.stdout))
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list((life / "batches").glob("*.json")), [])

    def test_foreign_pending_capture_refused_without_journal(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        args = argparse.Namespace(vault=str(self.vault), cwd=str(self.vault), path=str(self.vault / "wiki/other.md"),
                                  owner="foreign", tool="write")
        MODULE.LIFECYCLE.capture(args)
        with self.assertRaisesRegex(MODULE.BatchError, "another writer"):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertEqual(list((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")), [])

    def test_modes_existing_and_new_honor_umask(self):
        target = self.vault / "wiki/old.md"
        target.write_text(PAGE_A)
        target.chmod(0o640)
        bundle = self.bundle(self.operation("wiki/old.md", PAGE_B, MODULE.sha(PAGE_A.encode())),
                             self.operation("wiki/newdir/new.md"))
        plan = self.inspect(bundle)
        previous = os.umask(0o027)
        try:
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE((self.vault / "wiki/newdir").stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE((self.vault / "wiki/newdir/new.md").stat().st_mode), 0o640)

    def test_bridge_classifies_lifecycle_failure_after_journal(self):
        bridge = load_source("batch_bridge_fixture", str(ROOT / "scripts/pi_wiki_tools.py"))
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}))
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        with mock.patch.object(bridge, "load_source", return_value=MODULE), \
             mock.patch.object(bridge.cli, "config_path", return_value=self.config), \
             mock.patch.object(MODULE, "_publish", side_effect=MODULE.LIFECYCLE.LifecycleError("fixture")):
            result = bridge.run_batch("batch-apply", {"operations": bundle["operations"], "planHash": plan["planHash"]})
        self.assertEqual(result["code"], "batch-interrupted")
        self.assertEqual(len(list((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))), 1)

    def test_ledger_hardlink_rejection_is_opt_in_and_precedes_byte_reads(self):
        evidence = self.vault / "wiki/meta/evidence"
        evidence.mkdir(parents=True)
        record = evidence / "asset-one.json"
        outside = Path(self.temp.name) / "outside-record.json"
        outside.write_bytes(b"synthetic ledger bytes")
        os.link(outside, record)
        self.assertEqual(record.stat().st_nlink, 2)
        self.assertEqual(MODULE._ledger_files(self.vault), {record.name: b"synthetic ledger bytes"})
        with mock.patch.object(MODULE.os, "fdopen", side_effect=AssertionError("read before hardlink check")):
            with self.assertRaisesRegex(MODULE.BatchError, "hardlink"):
                MODULE._ledger_files(self.vault, reject_hardlinks=True)

    def test_source_capture_history_is_read_only_and_returns_validated_journals(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        self.assertEqual(MODULE.source_capture_history(self.vault), [])
        self.assertFalse((self.vault / ".vault-meta").exists())
        bundle = self.bundle({"path": ".raw/agent-captures/reference.txt", "expectedHash": None,
                              "content": "immutable payload\\n"})
        preview = MODULE.inspect(self.vault, bundle, self.config, "source-capture")
        self.assertEqual(MODULE.source_capture_history(self.vault), [])
        self.assertFalse((self.vault / ".vault-meta").exists())
        applied = MODULE.apply(self.vault, bundle, self.config, preview["planHash"], "source-capture")
        history = MODULE.source_capture_history(self.vault)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["batchId"], applied["batchId"])
        self.assertEqual(history[0]["phase"], "complete")
        self.assertEqual(history[0]["targets"], {
            ".raw/agent-captures/reference.txt": MODULE.sha(b"immutable payload\\n")})

    def test_two_page_batch_one_approval_navigation_and_log(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        self.assertEqual(plan["targets"], ["wiki/alpha.md", "wiki/beta.md"])
        result = MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual((self.vault / "wiki/alpha.md").read_text(), PAGE_A)
        self.assertEqual((self.vault / "wiki/beta.md").read_text(), PAGE_B)
        index = (self.vault / "wiki/index.md").read_text()
        log = (self.vault / "wiki/log.md").read_text()
        self.assertIn("alpha.md", index)
        self.assertIn("beta.md", index)
        self.assertIn("Creation", log)
        self.assertIn("alpha.md", log)
        self.assertIn("beta.md", log)
        before = log
        replay = MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertTrue(replay["noop"])
        self.assertEqual((self.vault / "wiki/log.md").read_text(), before)

    def test_invalid_or_conflicting_second_target_rejects_before_first_write(self):
        first = self.operation()
        invalid = self.operation("wiki/beta.md", "not frontmatter")
        bad_bundle = self.bundle(first, invalid)
        with self.assertRaises(MODULE.BatchError):
            self.inspect(bad_bundle)
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        (self.vault / "wiki/Beta.md").write_text(PAGE_B)
        conflict = self.bundle(first, self.operation("wiki/beta.md", PAGE_B))
        with self.assertRaises(MODULE.BatchError):
            self.inspect(conflict)
        self.assertFalse((self.vault / "wiki/alpha.md").exists())

    def test_draft_validation_uses_the_bundle_version_and_still_refuses_non_concepts(self):
        naive = "---\ntype: note\nstale_after: 2026-06-30T14:00:00\n---\nBody\n"
        index = self.vault / "wiki/index.md"
        index.write_text('---\nokf_version: "0.2"\n---\n')
        self.inspect(self.bundle(self.operation(content=naive)))
        index.write_text('---\nokf_version: "0.3"\n---\n')
        with self.assertRaisesRegex(MODULE.BatchError, "stale_after"):
            self.inspect(self.bundle(self.operation(content=naive)))
        self.inspect(self.bundle(self.operation(
            content=naive.replace("14:00:00", "14:00:00Z"))))
        # A page without frontmatter or type is refused on the write path even though
        # the same file already in a bundle only warns (OKF 3.2).
        for content in ("# Readme\n", "---\ntitle: No type\n---\nBody\n"):
            with self.assertRaisesRegex(MODULE.BatchError, "OKF validation"):
                self.inspect(self.bundle(self.operation("wiki/README.md", content)))

    def test_duplicate_case_and_ancestor_destinations_rejected(self):
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation(), self.operation("wiki/ALPHA.md", PAGE_B)))
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation("wiki/node", PAGE_A), self.operation("wiki/node/child.md", PAGE_B)))

    def test_case_colliding_shared_directory_prefixes_rejected_during_inspection(self):
        bundle = self.bundle(self.operation("wiki/Topic/Inner/a.md", PAGE_A),
                             self.operation("wiki/topic/inner/b.md", PAGE_B))
        before = self.vault_snapshot()
        with self.assertRaisesRegex(MODULE.BatchError, "case-insensitive directory collision"):
            self.inspect(bundle)
        self.assertEqual(self.vault_snapshot(), before)
        with self.assertRaisesRegex(MODULE.BatchError, "case-insensitive directory collision"):
            self.inspect(self.bundle(self.operation("wiki/Topic/a.md", PAGE_A),
                                     self.operation("wiki/topic/b.md", PAGE_B)))
        self.assertEqual(self.vault_snapshot(), before)

    def test_rejects_unapproved_content_and_user_preimage_drift(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        changed = self.bundle(self.operation(content=PAGE_A + "changed\n"))
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, changed, self.config, plan["planHash"])
        target = self.vault / "wiki/alpha.md"
        target.write_text("---\ntype: note\n---\n\n# User\n")
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertIn("User", target.read_text())

    def test_completed_apply_and_recover_verify_every_postimage(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        result = MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertTrue(MODULE.apply(self.vault, bundle, self.config, plan["planHash"])["noop"])
        self.assertTrue(MODULE.recover(self.vault, result["batchId"])["noop"])
        (self.vault / "wiki/beta.md").write_text("app edit\n")
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        with self.assertRaises(MODULE.BatchError):
            MODULE.recover(self.vault, result["batchId"])
        self.assertEqual((self.vault / "wiki/beta.md").read_text(), "app edit\n")

    def test_recovery_rejects_reordered_duplicate_and_invalid_journal_indexes(self):
        variants = ((1, 0), (-1, 1), (0, 2), (0, 0), (True, 1))
        for indexes in variants:
            with self.subTest(indexes=indexes), tempfile.TemporaryDirectory() as temp:
                vault = Path(temp) / "vault"
                (vault / "wiki").mkdir(parents=True)
                config = Path(temp) / "properties.json"
                bundle = self.bundle(self.operation(".raw/agent-captures/a.txt", "approved A"),
                                     self.operation(".raw/agent-captures/b.txt", "approved B"))
                plan = MODULE.inspect(vault, bundle, config, "source-capture")
                save = MODULE._save_journal

                def persist_then_interrupt(root, journal):
                    save(root, journal)
                    if journal["phase"] == "approved":
                        raise OSError("stop after approved journal")

                MODULE._save_journal = persist_then_interrupt
                try:
                    with self.assertRaisesRegex(OSError, "approved journal"):
                        MODULE.apply(vault, bundle, config, plan["planHash"], "source-capture")
                finally:
                    MODULE._save_journal = save
                journal_path = next((vault / ".vault-meta/lifecycle/batches").glob("*.json"))
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                for entry, index in zip(journal["entries"], indexes):
                    entry["index"] = index
                journal_path.write_text(json.dumps(journal), encoding="utf-8")
                with self.assertRaisesRegex(MODULE.BatchError, "indexes do not match"):
                    MODULE.recover(vault, journal["batchId"])
                self.assertFalse((vault / ".raw/agent-captures/a.txt").exists())
                self.assertFalse((vault / ".raw/agent-captures/b.txt").exists())

    def test_create_only_publication_refuses_boundary_arrival_and_cleans_temp(self):
        bundle = self.bundle(self.operation(".raw/agent-captures/immutable.txt", "approved payload"))
        plan = self.inspect(bundle, "source-capture")
        destination = self.vault / ".raw/agent-captures/immutable.txt"
        original_link = MODULE.os.link
        arrived = {"done": False}

        def arrival_then_link(src, dst, *args, **kwargs):
            if dst == "immutable.txt" and not arrived["done"]:
                arrived["done"] = True
                destination.write_bytes(b"concurrent owner bytes")
            return original_link(src, dst, *args, **kwargs)

        MODULE.os.link = arrival_then_link
        try:
            with self.assertRaisesRegex(MODULE.BatchError, "create-only target appeared"):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"], "source-capture")
        finally:
            MODULE.os.link = original_link
        self.assertTrue(arrived["done"])
        self.assertEqual(destination.read_bytes(), b"concurrent owner bytes")
        self.assertEqual(list(destination.parent.glob(".batch-*.tmp")), [])
        journal = json.loads(next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
        self.assertEqual(journal["phase"], "approved")
        self.assertEqual(journal["entries"][0]["state"], "publishing")

    def test_recovery_after_first_publication_and_journal_interruption(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        raised = {"done": False}
        def interrupt(vault, journal):
            if not raised["done"] and journal["entries"][0]["state"] == "published" and journal["entries"][1]["state"] == "pending":
                raised["done"] = True
                raise OSError("simulated journal interruption after first publication")
            return save(vault, journal)
        MODULE._save_journal = interrupt
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        self.assertTrue((self.vault / "wiki/alpha.md").exists())
        self.assertFalse((self.vault / "wiki/beta.md").exists())
        journal_path = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        journal = json.loads(journal_path.read_text())
        result = MODULE.recover(self.vault, journal["batchId"])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual((self.vault / "wiki/beta.md").read_text(), PAGE_B)

    def interrupted_after_first_publication(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/sub/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        def interrupt(vault, journal):
            if journal["entries"][0]["state"] == "published" and journal["entries"][1]["state"] == "pending":
                raise OSError("simulated interruption after first publication")
            return save(vault, journal)
        with mock.patch.object(MODULE, "_save_journal", interrupt), self.assertRaises(OSError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        journal_path = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        return json.loads(journal_path.read_text())["batchId"]

    def test_recover_reports_the_writer_lock_only_once_it_is_held(self):
        batch_id = self.interrupted_after_first_publication()
        lock = self.vault / ".vault-meta/lifecycle/batches/writer.lock"
        observed = []
        def on_locked():
            fd = os.open(lock, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed.append("held")
            finally:
                os.close(fd)
        MODULE.recover(self.vault, batch_id, on_locked=on_locked)
        self.assertEqual(observed, ["held"])
        called = []
        with mock.patch.object(MODULE.fcntl, "flock", side_effect=BlockingIOError("lock wait")):
            with self.assertRaises(BlockingIOError):
                MODULE.recover(self.vault, batch_id, on_locked=lambda: called.append(True))
        self.assertEqual(called, [], "the callback never fires while the lock is not held")

    def test_recover_removes_only_this_batchs_interrupted_publication_copies(self):
        batch_id = self.interrupted_after_first_publication()
        other = "11111111-1111-4111-8111-111111111111"
        digits = "0123456789abcdef" * 2
        stale = [self.vault / f"wiki/.batch-{batch_id}-{digits}.tmp", self.vault / f"wiki/sub/.batch-{batch_id}-{digits}.tmp"]
        for path in stale:
            path.parent.mkdir(exist_ok=True)
            path.write_text("partial")
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("precious")
        stale_link = self.vault / f"wiki/.batch-{batch_id}-{'a' * 32}.tmp"
        stale_link.symlink_to(outside)
        keep = [self.vault / f"wiki/.batch-{other}-{digits}.tmp", self.vault / f"wiki/.batch-{batch_id}-nothex.tmp",
                self.vault / f"wiki/.batch-{batch_id}-{digits}.tmp.keep", self.vault / "wiki/notes.tmp"]
        for path in keep:
            path.write_text("keep")
        MODULE.recover(self.vault, batch_id)
        for path in [*stale, stale_link]:
            self.assertFalse(path.is_symlink() or path.exists(), path.name)
        self.assertEqual(outside.read_text(), "precious", "a symlinked copy is unlinked, never followed")
        for path in keep:
            self.assertEqual(path.read_text(), "keep", path.name)
        self.assertEqual((self.vault / "wiki/sub/beta.md").read_text(), PAGE_B)

    def test_interrupted_record_and_finalization_recover_only_remaining_work(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        lifecycle = MODULE._call_lifecycle
        failed = {"once": False}
        def interrupt(vault, path, batch_id, action, config=None, expected_config=None):
            if action == "record" and path.name == "beta.md" and not failed["once"]:
                failed["once"] = True
                raise MODULE.BatchError("simulated record interruption")
            return lifecycle(vault, path, batch_id, action, config, expected_config)
        MODULE._call_lifecycle = interrupt
        try:
            with self.assertRaises(MODULE.BatchError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._call_lifecycle = lifecycle
        journal_path = next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        journal = json.loads(journal_path.read_text())
        self.assertTrue(journal["entries"][0]["recorded"])
        self.assertFalse(journal["entries"][1]["recorded"])
        failed = {"once": False}
        def interrupt_finalize(vault, path, batch_id, action, config=None, expected_config=None):
            if action == "finalize" and not failed["once"]:
                failed["once"] = True
                raise MODULE.BatchError("simulated finalize interruption")
            return lifecycle(vault, path, batch_id, action, config, expected_config)
        MODULE._call_lifecycle = interrupt_finalize
        try:
            with self.assertRaises(MODULE.BatchError):
                MODULE.recover(self.vault, journal["batchId"])
        finally:
            MODULE._call_lifecycle = lifecycle
        self.assertEqual(MODULE.recover(self.vault, journal["batchId"])["phase"], "complete")

    def test_finalization_boundary_prevents_stale_navigation_rollback(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"retrievalRefresh": False}}), encoding="utf-8")
        bundle = self.bundle(self.operation("wiki/new.md", PAGE_A))
        plan = self.inspect(bundle)
        save = MODULE._save_journal

        def interrupt_complete(vault, journal):
            if journal["phase"] == "complete":
                raise OSError("simulated interruption after lifecycle finalization")
            return save(vault, journal)

        MODULE._save_journal = interrupt_complete
        try:
            with self.assertRaisesRegex(OSError, "after lifecycle finalization"):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        self.assertEqual(journal["phase"], "finalizing")
        index = (self.vault / "wiki/index.md").read_text(encoding="utf-8")
        log = (self.vault / "wiki/log.md").read_bytes()
        self.assertIn("new.md", index)
        with self.assertRaisesRegex(MODULE.BatchError, "finalization may have published"):
            MODULE.rollback(self.vault, journal["batchId"])
        self.assertEqual((self.vault / "wiki/new.md").read_text(encoding="utf-8"), PAGE_A)
        recovered = MODULE.recover(self.vault, journal["batchId"])
        self.assertEqual(recovered["phase"], "complete")
        self.assertEqual((self.vault / "wiki/index.md").read_text(encoding="utf-8"), index)
        self.assertEqual((self.vault / "wiki/log.md").read_bytes(), log)

    def test_recovery_refuses_valid_config_identity_drift(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"guard": True}}), encoding="utf-8")
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        save = MODULE._save_journal

        def persist_then_interrupt(vault, journal):
            save(vault, journal)
            if journal["phase"] == "approved":
                raise OSError("simulated stop after approval journal")

        MODULE._save_journal = persist_then_interrupt
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        alternate = Path(self.temp.name) / "alternate-properties.json"
        alternate.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"guard": True}}), encoding="utf-8")
        cli = subprocess.run([sys.executable, str(CLI), "batch-recover", "--batch-id", journal["batchId"],
                              "--vault", str(self.vault), "--config", str(alternate), "--json"],
                             text=True, capture_output=True)
        self.assertNotEqual(cli.returncode, 0)
        self.assertEqual(cli.stderr, "")
        error = json.loads(cli.stdout)
        self.assertEqual(error["code"], "command-error")
        self.assertIn("config identity changed", error["error"])
        with self.assertRaisesRegex(MODULE.BatchError, "config identity changed"):
            MODULE.recover(self.vault, journal["batchId"], alternate)
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"guard": False}}), encoding="utf-8")
        with self.assertRaisesRegex(MODULE.BatchError, "config identity changed"):
            MODULE.recover(self.vault, journal["batchId"], self.config)
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        saved = json.loads(next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
        self.assertEqual(saved["phase"], "approved")

    def test_recovery_rechecks_config_under_lock_before_publication(self):
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"guard": True}}), encoding="utf-8")
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        save = MODULE._save_journal

        def persist_then_interrupt(vault, journal):
            save(vault, journal)
            if journal["phase"] == "approved":
                raise OSError("simulated stop after approved journal")

        MODULE._save_journal = persist_then_interrupt
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        preflight = MODULE._preflight_recovery

        def change_config_after_preflight(vault, data):
            preflight(vault, data)
            self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"guard": False}}), encoding="utf-8")

        MODULE._preflight_recovery = change_config_after_preflight
        try:
            with self.assertRaisesRegex(MODULE.BatchError, "config identity changed"):
                MODULE.recover(self.vault, journal["batchId"], self.config)
        finally:
            MODULE._preflight_recovery = preflight
        self.assertFalse((self.vault / "wiki/alpha.md").exists())

    def test_batch_finalization_refreshes_bm25_by_config_default_and_replay_is_noop(self):
        modes = ("missing", "omitted", "null", "true", "false")
        for mode in modes:
            with self.subTest(retrievalRefresh=mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                vault = root / "vault"
                (vault / "wiki").mkdir(parents=True)
                (vault / "wiki/existing.md").write_text("---\ntype: note\n---\n\n# Existing\n", encoding="utf-8")
                config = root / "properties.json"
                if mode != "missing":
                    settings = {"vaultPath": str(vault)}
                    if mode == "omitted":
                        settings["features"] = {}
                    elif mode == "null":
                        settings["features"] = {"retrievalRefresh": None}
                    else:
                        settings["features"] = {"retrievalRefresh": mode == "true"}
                    config.write_text(json.dumps(settings), encoding="utf-8")
                INDEX.build(vault)
                index = vault / ".vault-meta/retrieval/bm25.json"
                before = index.read_bytes()
                content = "---\ntype: note\n---\n\n# New Entry\n\nrefreshedbatchterm\n"
                bundle = self.bundle(self.operation("wiki/new.md", content))
                plan = MODULE.inspect(vault, bundle, config)
                result = MODULE.apply(vault, bundle, config, plan["planHash"])
                self.assertEqual(result["phase"], "complete")
                refreshed = index.read_bytes()
                enabled = mode != "false"
                if enabled:
                    self.assertNotEqual(refreshed, before)
                    env = {"PATH": __import__("os").environ["PATH"], "HOME": temp}
                    searched = subprocess.run([sys.executable, str(CLI), "search", "refreshedbatchterm",
                                               "--vault", str(vault), "--config", str(config), "--json"],
                                              cwd=temp, env=env, text=True, capture_output=True)
                    self.assertEqual(searched.returncode, 0, searched.stderr)
                    response = json.loads(searched.stdout)
                    self.assertEqual(response["freshness"], "current-by-stat")
                    self.assertTrue(any(item["path"] == "wiki/new.md" for item in response["results"]))
                else:
                    self.assertEqual(refreshed, before)
                    env = {"PATH": __import__("os").environ["PATH"], "HOME": temp}
                    searched = subprocess.run([sys.executable, str(CLI), "search", "refreshedbatchterm",
                                               "--vault", str(vault), "--config", str(config), "--json"],
                                              cwd=temp, env=env, text=True, capture_output=True)
                    self.assertEqual(searched.returncode, 0, searched.stderr)
                    self.assertEqual(json.loads(searched.stdout)["freshness"], "stale")
                log = (vault / "wiki/log.md").read_bytes()
                index_stat = index.stat().st_mtime_ns
                replay = MODULE.apply(vault, bundle, config, plan["planHash"])
                self.assertTrue(replay["noop"])
                self.assertEqual(index.read_bytes(), refreshed)
                self.assertEqual(index.stat().st_mtime_ns, index_stat)
                self.assertEqual((vault / "wiki/log.md").read_bytes(), log)

    def test_partial_rollback_preserves_concurrent_edit_then_resumes(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        lifecycle = MODULE._call_lifecycle
        fail = {"once": False}

        def interrupt_record(vault, path, batch_id, action, config=None, expected_config=None):
            if action == "record" and path.name == "beta.md" and not fail["once"]:
                fail["once"] = True
                raise MODULE.BatchError("leave reviewed batch recoverable before finalization")
            return lifecycle(vault, path, batch_id, action, config, expected_config)

        MODULE._call_lifecycle = interrupt_record
        try:
            with self.assertRaises(MODULE.BatchError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._call_lifecycle = lifecycle
        journal = next(json.loads(path.read_text()) for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        beta = self.vault / "wiki/beta.md"
        beta.write_text("concurrent app edit\n")
        partial = MODULE.rollback(self.vault, journal["batchId"])
        self.assertFalse(partial["rolledBack"])
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        self.assertEqual(beta.read_text(), "concurrent app edit\n")
        beta.write_text(PAGE_B)
        final = MODULE.rollback(self.vault, journal["batchId"])
        self.assertTrue(final["rolledBack"])
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        self.assertFalse(beta.exists())

    def test_rollback_clean_record_acknowledgement_retries_for_preimage_and_absence(self):
        original = "---\ntype: note\n---\n\n# Original\n"
        cases = (("wiki/previous.md", original), ("wiki/created.md", None))
        for raw_path, before in cases:
            with self.subTest(path=raw_path):
                target = self.vault / raw_path
                if before is not None:
                    target.write_text(before, encoding="utf-8")
                after = PAGE_B
                bundle = self.bundle(self.operation(raw_path, after,
                                                    MODULE.sha(before.encode()) if before is not None else None))
                plan = self.inspect(bundle)
                original_call = MODULE._call_lifecycle
                failed = {"once": False}

                def interrupt_apply_record(vault, path, batch_id, action, config=None, expected_config=None):
                    if action == "record" and not failed["once"]:
                        failed["once"] = True
                        raise MODULE.BatchError("simulated stop before forward record")
                    return original_call(vault, path, batch_id, action, config, expected_config)

                MODULE._call_lifecycle = interrupt_apply_record
                try:
                    with self.assertRaises(MODULE.BatchError):
                        MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
                finally:
                    MODULE._call_lifecycle = original_call
                journal = next(json.loads(path.read_text(encoding="utf-8"))
                               for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json")
                               if json.loads(path.read_text(encoding="utf-8"))["entries"][0]["path"] == raw_path)
                fail_save = {"once": False}
                save = MODULE._save_journal

                def interrupt_rollback_ack(vault, data):
                    if data["entries"][0]["state"] == "rolled-back" and data["entries"][0]["recorded"] and not fail_save["once"]:
                        fail_save["once"] = True
                        raise OSError("simulated stop after rollback clean record")
                    return save(vault, data)

                MODULE._save_journal = interrupt_rollback_ack
                try:
                    with self.assertRaisesRegex(OSError, "after rollback clean record"):
                        MODULE.rollback(self.vault, journal["batchId"])
                finally:
                    MODULE._save_journal = save
                journal_file = next(path for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json")
                                    if json.loads(path.read_text(encoding="utf-8"))["batchId"] == journal["batchId"])
                saved = json.loads(journal_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["entries"][0]["state"], "rolled-back")
                self.assertFalse(saved["entries"][0]["recorded"])
                state_path = self.vault / ".vault-meta/lifecycle/state.json"
                self.assertNotIn(str(target), json.loads(state_path.read_text(encoding="utf-8"))["pending"])
                recovered = MODULE.rollback(self.vault, journal["batchId"])
                self.assertTrue(recovered["rolledBack"])
                self.assertEqual(target.read_text(encoding="utf-8") if before is not None else None, before)

    def test_ledger_authority_requires_flat_canonical_paths_before_any_state_or_target_write(self):
        source = EVIDENCE.make_source("https://example.test/source", b"evidence")
        claim = EVIDENCE.make_claim("claim-nested", "Claim", support=[source["id"]])
        for record in (source, claim):
            nested_path = f"wiki/meta/evidence/selected/{record['id']}.json"
            nested = self.bundle(self.operation(nested_path, json.dumps(record, sort_keys=True)))
            before = self.vault_snapshot()
            with self.subTest(kind=record["kind"], phase="inspect"):
                with self.assertRaisesRegex(MODULE.BatchError, "canonical evidence ledger path"):
                    self.inspect(nested, "wiki-ledger")
                self.assertEqual(self.vault_snapshot(), before)
            with self.subTest(kind=record["kind"], phase="apply"):
                with self.assertRaisesRegex(MODULE.BatchError, "canonical evidence ledger path"):
                    MODULE.apply(self.vault, nested, self.config, "a" * 64, "wiki-ledger")
                self.assertEqual(self.vault_snapshot(), before)

        mixed = self.bundle(
            self.operation(EVIDENCE.record_path(source), json.dumps(source, sort_keys=True)),
            self.operation(f"wiki/meta/evidence/selected/{claim['id']}.json", json.dumps(claim, sort_keys=True)),
        )
        before = self.vault_snapshot()
        with self.assertRaisesRegex(MODULE.BatchError, "canonical evidence ledger path"):
            self.inspect(mixed, "wiki-ledger")
        with self.assertRaisesRegex(MODULE.BatchError, "canonical evidence ledger path"):
            MODULE.apply(self.vault, mixed, self.config, "b" * 64, "wiki-ledger")
        self.assertEqual(self.vault_snapshot(), before)
        self.assertFalse((self.vault / "wiki/meta").exists())
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_ledger_authority_refuses_source_id_that_does_not_match_locator_and_hash(self):
        good = EVIDENCE.make_source("https://example.test/source", b"evidence")
        forged = dict(good, id="source-" + "f" * 24)
        bundle = self.bundle(self.operation(EVIDENCE.record_path(forged), json.dumps(forged, sort_keys=True)))
        before = self.vault_snapshot()
        with self.assertRaisesRegex(MODULE.BatchError, f"expected {good['id']}"):
            self.inspect(bundle, "wiki-ledger")
        with self.assertRaisesRegex(MODULE.BatchError, f"expected {good['id']}"):
            MODULE.apply(self.vault, bundle, self.config, "a" * 64, "wiki-ledger")
        self.assertEqual(self.vault_snapshot(), before)

    def test_batch_temp_cleanup_refuses_symlink_and_leaves_other_names_alone(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        directory = MODULE._batches_path(self.vault)
        directory.mkdir(parents=True)
        other = directory / '.state-unrelated'
        other.write_bytes(b'owner data')
        link = directory / '.state-123-0123456789abcdef'
        link.symlink_to(other)
        with self.assertRaisesRegex(MODULE.BatchError, 'unsafe unpublished'):
            MODULE.apply(self.vault, bundle, self.config, plan['planHash'])
        self.assertTrue(link.is_symlink())
        self.assertEqual(other.read_bytes(), b'owner data')
        self.assertFalse((self.vault / 'wiki/alpha.md').exists())
        # Status counts the other name and what cleanup refuses, but not a temporary apply would delete.
        self.assertEqual(MODULE.batch_status(self.vault)['unreadable'], 2)
        link.unlink()
        link.write_bytes(b'{"partial')
        link.chmod(0o600)
        status = MODULE.batch_status(self.vault)
        self.assertEqual((status['unfinishedCount'], status['unreadable']), (0, 1))
        self.assertTrue(link.exists(), 'status is read-only')

    def test_ledger_crash_before_receipt_rename(self):
        source = EVIDENCE.make_source("https://example.test/source", b"evidence")
        ledger = self.bundle(self.operation(EVIDENCE.record_path(source), json.dumps(source)))
        plan = self.inspect(ledger, "wiki-ledger")
        child = """
import json, os, sys, wiki_batch
from pathlib import Path
replace = os.replace
def interrupt(src, dst, **kwargs):
    if str(src).startswith('.state-') and json.loads((directory / src).read_bytes()).get('version') == 2:
        os._exit(73)
    return replace(src, dst, **kwargs)
vault = Path(sys.argv[1])
directory = wiki_batch._batches_path(vault)
os.replace = interrupt
wiki_batch.apply(vault, json.load(sys.stdin), Path(sys.argv[2]), sys.argv[3], 'wiki-ledger')
"""
        result = subprocess.run([sys.executable, "-c", child, self.vault, self.config, plan["planHash"]],
                                cwd=ROOT / "scripts", input=json.dumps(ledger), text=True)
        self.assertEqual(result.returncode, 73)
        directory = MODULE._batches_path(self.vault)
        orphan, = directory.glob(".state-*")
        journal, = directory.glob("*.json")
        self.assertEqual(json.loads(orphan.read_bytes())["phase"], "complete")
        self.assertEqual(MODULE.recover(self.vault, journal.stem, self.config)["phase"], "complete")
        self.assertFalse(orphan.exists())
        self.assertTrue(MODULE.apply(self.vault, ledger, self.config, plan["planHash"], "wiki-ledger")["noop"])

    def test_existing_mismatching_source_record_does_not_block_unrelated_ledger_publication(self):
        good = EVIDENCE.make_source("https://example.test/source", b"evidence")
        legacy = dict(good, id="source-" + "e" * 24)
        stored = self.vault / EVIDENCE.record_path(legacy)
        stored.parent.mkdir(parents=True)
        stored.write_text(json.dumps(legacy, sort_keys=True), encoding="utf-8")
        ledger = self.bundle(self.operation(EVIDENCE.record_path(good), json.dumps(good, sort_keys=True)))
        plan = self.inspect(ledger, "wiki-ledger")
        MODULE.apply(self.vault, ledger, self.config, plan["planHash"], "wiki-ledger")
        self.assertTrue((self.vault / EVIDENCE.record_path(good)).is_file())

    def test_authorities_are_fixed_and_scoped(self):
        capture = self.bundle(self.operation(".raw/agent-captures/" + "a" * 64 + ".md", "# captured\n"))
        plan = self.inspect(capture, "source-capture")
        MODULE.apply(self.vault, capture, self.config, plan["planHash"], "source-capture")
        text_record = self.bundle(self.operation(".raw/agent-captures/" + "b" * 64 + ".txt", "plain text\n"))
        text_plan = self.inspect(text_record, "source-capture")
        MODULE.apply(self.vault, text_record, self.config, text_plan["planHash"], "source-capture")
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation(".raw/other.md", "x")), "source-capture")
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation(".raw/agent-captures/x.md", "changed", "0" * 64)), "source-capture")
        source = EVIDENCE.make_source("https://example.test/source", b"evidence")
        ledger = self.bundle(self.operation(EVIDENCE.record_path(source), json.dumps(source, sort_keys=True)))
        plan = self.inspect(ledger, "wiki-ledger")
        MODULE.apply(self.vault, ledger, self.config, plan["planHash"], "wiki-ledger")

    def test_symlink_and_case_collision_refused(self):
        (self.vault / "wiki/Elsewhere.md").write_text("existing")
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation("wiki/elsewhere.md")))
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (self.vault / "wiki/linked").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(MODULE.BatchError):
            self.inspect(self.bundle(self.operation("wiki/linked/a.md")))

    def test_rollback_refuses_to_clobber_concurrent_edit_and_restores_preimage(self):
        target = self.vault / "wiki/alpha.md"
        original = "---\ntype: note\n---\n\n# Before\n"
        target.write_text(original)
        bundle = self.bundle(self.operation(expected=MODULE.sha(original.encode()), content=PAGE_A))
        plan = self.inspect(bundle)
        result = MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        target.write_text("app edit\n")
        with self.assertRaises(MODULE.BatchError):
            MODULE.rollback(self.vault, result["batchId"])
        self.assertEqual(target.read_text(), "app edit\n")

    def test_config_identity_and_cli_exact_approval(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        self.config.write_text('{"vaultPath":"elsewhere"}')
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.config.unlink()
        path = Path(self.temp.name) / "bundle.json"
        path.write_text(json.dumps(bundle))
        cli = Path(__file__).resolve().parents[1] / "scripts/obsidian-second-brain.py"
        inspected = subprocess.run([sys.executable, str(cli), "batch-inspect", "--vault", str(self.vault),
                                    "--config", str(self.config), "--bundle", str(path), "--json"], text=True, capture_output=True)
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        plan_hash = json.loads(inspected.stdout)["planHash"]
        applied = subprocess.run([sys.executable, str(cli), "batch-apply", "--vault", str(self.vault),
                                  "--config", str(self.config), "--bundle", str(path), "--plan-hash", plan_hash, "--json"], text=True, capture_output=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)

    def test_invalid_config_fails_closed_for_direct_planning_and_apply(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        invalid_configs = (
            '{"vaultPath":null,"features":{"guard":"bad"}}',
            '{invalid json',
            '[]',
        )
        for invalid in invalid_configs:
            with self.subTest(config=invalid):
                self.config.write_text(invalid, encoding="utf-8")
                with self.assertRaises(MODULE.BatchError):
                    MODULE.inspect(self.vault, bundle, self.config)
                with self.assertRaises(MODULE.BatchError):
                    MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
                self.assertFalse((self.vault / "wiki/alpha.md").exists())
                self.assertFalse((self.vault / ".vault-meta").exists())
        self.config.unlink()
        # Missing config plus an explicit vault remains a supported boundary.
        fresh = self.inspect(bundle)
        self.assertEqual(MODULE.apply(self.vault, bundle, self.config, fresh["planHash"])["phase"], "complete")

    def test_invalid_config_blocks_direct_recovery_and_rollback(self):
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        def persist_then_interrupt(vault, journal):
            save(vault, journal)
            if journal["phase"] == "approved":
                raise OSError("simulated stop before first publication")
        MODULE._save_journal = persist_then_interrupt
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        self.config.write_text('{"vaultPath":null,"features":{"guard":"bad"}}', encoding="utf-8")
        with self.assertRaisesRegex(MODULE.BatchError, "invalid selected integration config"):
            MODULE.recover(self.vault, journal["batchId"])
        with self.assertRaisesRegex(MODULE.BatchError, "invalid selected integration config"):
            MODULE.rollback(self.vault, journal["batchId"])
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        saved = json.loads(next((self.vault / ".vault-meta/lifecycle/batches").glob("*.json")).read_text())
        self.assertEqual(saved["phase"], "approved")

    def test_recovery_preflights_all_targets_before_any_publication(self):
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        interrupted = {"once": False}

        def save_then_interrupt(vault, journal):
            save(vault, journal)
            if journal["phase"] == "approved" and not interrupted["once"]:
                interrupted["once"] = True
                raise OSError("simulated interruption after approved journal persisted")

        MODULE._save_journal = save_then_interrupt
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        (self.vault / "wiki/beta.md").write_text("concurrent edit\n", encoding="utf-8")
        with self.assertRaisesRegex(MODULE.BatchError, "recovery preflight"):
            MODULE.recover(self.vault, journal["batchId"])
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        self.assertEqual((self.vault / "wiki/beta.md").read_text(encoding="utf-8"), "concurrent edit\n")
        self.assertFalse((self.vault / ".vault-meta/lifecycle/state.json").exists())

    def test_clean_lifecycle_record_acknowledgement_can_be_recovered(self):
        target = self.vault / "wiki/alpha.md"
        target.write_text(PAGE_A, encoding="utf-8")
        log = self.vault / "wiki/log.md"
        log.write_bytes(b"existing log\n")
        bundle = self.bundle(self.operation(expected=MODULE.sha(PAGE_A.encode())))
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        interrupted = {"once": False}

        def interrupt_record_ack(vault, journal):
            if journal["entries"][0]["recorded"] and not interrupted["once"]:
                interrupted["once"] = True
                raise OSError("simulated interruption after clean record")
            return save(vault, journal)

        MODULE._save_journal = interrupt_record_ack
        try:
            with self.assertRaisesRegex(OSError, "after clean record"):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        self.assertFalse(journal["entries"][0]["recorded"])
        state_path = self.vault / ".vault-meta/lifecycle/state.json"
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["pending"], {})
        recovered = MODULE.recover(self.vault, journal["batchId"])
        self.assertEqual(recovered["phase"], "complete")
        self.assertEqual(target.read_text(encoding="utf-8"), PAGE_A)
        self.assertEqual(log.read_bytes(), b"existing log\n")

    def test_clean_record_retry_does_not_acknowledge_foreign_owner_state(self):
        target = self.vault / "wiki/alpha.md"
        target.write_text(PAGE_A, encoding="utf-8")
        bundle = self.bundle(self.operation(expected=MODULE.sha(PAGE_A.encode())))
        plan = self.inspect(bundle)
        save = MODULE._save_journal
        interrupted = {"once": False}

        def interrupt_record_ack(vault, journal):
            if journal["entries"][0]["recorded"] and not interrupted["once"]:
                interrupted["once"] = True
                raise OSError("simulated interruption after clean record")
            return save(vault, journal)

        MODULE._save_journal = interrupt_record_ack
        try:
            with self.assertRaises(OSError):
                MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        finally:
            MODULE._save_journal = save
        journal = next(json.loads(path.read_text(encoding="utf-8"))
                       for path in (self.vault / ".vault-meta/lifecycle/batches").glob("*.json"))
        MODULE.LIFECYCLE.capture(argparse.Namespace(vault=str(self.vault), cwd=str(self.vault),
                                                    path=str(target), owner="foreign", tool="other"))
        with self.assertRaisesRegex(MODULE.BatchError, "does not match a captured owner/tool pair"):
            MODULE.recover(self.vault, journal["batchId"])
        self.assertFalse(journal["entries"][0]["recorded"])
        self.assertEqual(target.read_text(encoding="utf-8"), PAGE_A)

    def test_broken_git_pointer_refuses_before_creating_state(self):
        (self.vault / ".git").write_text("gitdir: missing-worktree\n")
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        before = self.vault_snapshot()
        with self.assertRaisesRegex(MODULE.BatchError, "not safely Git-excluded"):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertEqual(self.vault_snapshot(), before)

    def test_git_state_must_be_effectively_ignored_before_journaling(self):
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        bundle = self.bundle(self.operation())
        plan = self.inspect(bundle)
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertFalse((self.vault / "wiki/alpha.md").exists())
        (self.vault / ".gitignore").write_text("/.vault-meta/lifecycle/\n")
        applied = MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertEqual(applied["phase"], "complete")

    def test_foreign_lifecycle_owner_blocks_before_any_batch_write(self):
        page = self.vault / "wiki/alpha.md"
        MODULE.LIFECYCLE.capture(argparse.Namespace(vault=str(self.vault), cwd=str(self.vault), path=str(page), owner="foreign", tool="other"))
        bundle = self.bundle(self.operation(), self.operation("wiki/beta.md", PAGE_B))
        plan = self.inspect(bundle)
        with self.assertRaises(MODULE.BatchError):
            MODULE.apply(self.vault, bundle, self.config, plan["planHash"])
        self.assertFalse(page.exists())
        self.assertFalse((self.vault / "wiki/beta.md").exists())


if __name__ == "__main__":
    unittest.main()
