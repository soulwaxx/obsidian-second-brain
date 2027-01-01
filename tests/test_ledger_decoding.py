"""Every reader and writer of ledger records refuses an ambiguous one (duplicate JSON keys)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
import evidence_ledger
import wiki_evidence

BATCH = load_source("ledger_decoding_batch", str(ROOT / "scripts/wiki_batch.py"))
REPORTS = load_source("ledger_decoding_reports", str(ROOT / "scripts/evidence_reports.py"))
BASELINES = load_source("ledger_decoding_baselines", str(ROOT / "scripts/source_baselines.py"))
DRIFT = load_source("ledger_decoding_drift", str(ROOT / "scripts/source_drift.py"))

CLAIM = json.dumps(evidence_ledger.make_claim("claim-one", "A claim"))
PEER = evidence_ledger.make_claim("claim-peer", "A peer claim")
REVIEW = '"review": {"status": "unreviewed"}'
# Each one passes validate_record when the last value wins.
AMBIGUOUS = {
    "top-identical": CLAIM[:-1] + ', "kind": "claim"}',
    "top-conflicting": CLAIM[:-1] + ', "statement": "Another claim"}',
    "nested-identical": CLAIM.replace(REVIEW, '"review": {"status": "unreviewed", "status": "unreviewed"}'),
    "nested-conflicting": CLAIM.replace(REVIEW, '"review": {"status": "reviewed", "status": "unreviewed"}'),
    "deep-unknown-field": CLAIM[:-1] + ', "x-note": [{"y": {"k": 1, "k": 2}}]}',
}


def older_release():
    """Decode as releases before strict ledger decoding did: the last duplicate key wins."""
    real = json.loads

    def lenient(text, *args, **kwargs):
        kwargs.pop("object_pairs_hook", None)
        return real(text, *args, **kwargs)

    return mock.patch("json.loads", lenient)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class LedgerDecodingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.reset()

    def reset(self):
        base = Path(tempfile.mkdtemp(dir=self.temp.name)).resolve()
        self.vault = base / "vault"
        self.evidence = self.vault / "wiki/meta/evidence"
        self.evidence.mkdir(parents=True)
        self.config = base / "config.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        self.peer = self.write("claim-peer", json.dumps(PEER))
        self.target = self.evidence / "claim-one.json"

    def write(self, identity: str, text: str, encoding: str = "utf-8") -> Path:
        path = self.evidence / (identity + ".json")
        path.write_bytes(text.encode(encoding))
        return path

    @staticmethod
    def operation(text: str, before: bytes | None = None, identity: str = "claim-one") -> dict:
        return {"path": f"wiki/meta/evidence/{identity}.json",
                "expectedHash": sha(before) if before is not None else None, "content": text}

    def inspect(self, *operations):
        return BATCH.inspect(self.vault, {"version": 1, "operations": list(operations)}, self.config, "wiki-ledger")

    def apply(self, *operations):
        bundle = {"version": 1, "operations": list(operations)}
        return BATCH.apply(self.vault, bundle, self.config, self.inspect(*operations)["planHash"], "wiki-ledger")

    def interrupted_apply(self, stage: str, *operations) -> Path:
        """Leave an unfinished journal, either before the first publication or after the last one."""
        if stage == "pending":
            patch = mock.patch.object(BATCH, "_publish_entries", side_effect=RuntimeError("stop"))
        else:
            real = BATCH._save_journal

            def save(vault, journal):
                if journal["phase"] == "complete":
                    raise RuntimeError("stop")
                return real(vault, journal)

            patch = mock.patch.object(BATCH, "_save_journal", save)
        with patch, self.assertRaisesRegex(RuntimeError, "stop"):
            self.apply(*operations)
        journal, = BATCH._batches_path(self.vault).glob("*.json")
        return journal

    def assert_refused_everywhere(self, raw: bytes, reason: str):
        with self.subTest(reader="wiki_evidence"), self.assertRaisesRegex(ValueError, "claim-one.json.*" + reason):
            wiki_evidence._ledger(self.vault)
        with self.subTest(reader="evidence_reports"):
            records, status = REPORTS._load_ledger(self.vault)
            self.assertEqual(set(records), {"claim-peer"})
            invalid, = status["invalidRecords"]
            self.assertEqual(invalid["path"], "claim-one.json")
            self.assertRegex(invalid["detail"], reason)
        with self.subTest(reader="source_baselines"), self.assertRaisesRegex(ValueError, "claim-one.json.*" + reason):
            BASELINES._ledger_records(self.vault)
        with self.subTest(reader="source_drift"):
            records, raw_records, issues = DRIFT._load(self.vault)
            self.assertEqual(set(records), {"claim-peer"})
            self.assertEqual(issues, [{"path": "wiki/meta/evidence/claim-one.json", "state": "invalid",
                                       "reason": "invalid-ledger-record"}])
            self.assertEqual(raw_records["claim-one.json"], raw)
        with self.subTest(reader="wiki_batch"), self.assertRaisesRegex(BATCH.BatchError, "claim-one.json.*" + reason):
            BATCH._ledger_snapshot(self.vault)
        self.assertEqual(self.target.read_bytes(), raw)

    def test_readers_refuse_an_ambiguous_record_and_keep_valid_peers(self):
        for variant, text in AMBIGUOUS.items():
            with self.subTest(variant=variant):
                self.assertNotEqual(text, CLAIM)
                self.write("claim-one", text)
                self.assert_refused_everywhere(text.encode(), "duplicate key")

    def test_readers_agree_that_a_record_is_utf8_without_bom(self):
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                self.write("claim-one", CLAIM, encoding)
                self.assert_refused_everywhere(CLAIM.encode(encoding), ".")

    def test_readers_refuse_an_extremely_nested_record_and_keep_valid_peers(self):
        text = '{"x": ' + "[" * 120_000 + "]" * 120_000 + "}"
        self.write("claim-one", text)
        # Python 3.14+ stops at the end of the thread's stack, whose size differs between builds on the
        # main thread, and 3.12 stops at a fixed depth, which overruns a stack of 1 MiB. 8 MiB suits both.
        previous = threading.stack_size(8 * 1024 * 1024)
        try:
            with ThreadPoolExecutor(1) as pool:
                pool.submit(self.assert_refused_everywhere, text.encode(), "nested too deeply").result()
        finally:
            threading.stack_size(previous)

    def test_writers_refuse_an_ambiguous_draft(self):
        for variant, text in AMBIGUOUS.items():
            with self.subTest(variant=variant, writer="inspect"), self.assertRaisesRegex(BATCH.BatchError, "duplicate key"):
                self.inspect(self.operation(text))
            with self.subTest(variant=variant, writer="dependencies"), self.assertRaisesRegex(BATCH.BatchError, "duplicate key"):
                BATCH._ledger_dependency_ids(self.vault, [self.operation(text)])
        self.assertFalse(self.target.exists())

    def test_existing_ambiguous_record_is_not_replaced_and_blocks_publication(self):
        raw = self.write("claim-one", AMBIGUOUS["top-conflicting"]).read_bytes()
        for operation in (self.operation(CLAIM, raw), self.operation(json.dumps(dict(PEER, id="claim-two")),
                                                                     identity="claim-two")):
            with self.assertRaisesRegex(BATCH.BatchError, "claim-one.json.*duplicate key"):
                self.inspect(operation)
        self.assertEqual(self.target.read_bytes(), raw)

    def test_recover_refuses_an_ambiguous_preimage_and_rollback_restores_its_bytes(self):
        for stage in ("pending", "published"):
            for variant in ("top-conflicting", "nested-identical"):
                with self.subTest(stage=stage, variant=variant):
                    self.reset()
                    raw = self.write("claim-one", AMBIGUOUS[variant]).read_bytes()
                    with older_release():
                        journal = self.interrupted_apply(stage, self.operation(CLAIM, raw))
                    state = journal.read_bytes(), self.target.read_bytes()
                    with self.assertRaisesRegex(BATCH.BatchError, "duplicate key"):
                        BATCH.recover(self.vault, journal.stem, self.config)
                    self.assertEqual((journal.read_bytes(), self.target.read_bytes()), state)
                    self.assertTrue(BATCH.rollback(self.vault, journal.stem, self.config)["rolledBack"])
                    self.assertEqual(self.target.read_bytes(), raw)
                    with self.assertRaisesRegex(ValueError, "duplicate key"):
                        wiki_evidence._ledger(self.vault)

    def test_recover_never_publishes_an_ambiguous_draft_and_rollback_unblocks_the_ledger(self):
        unrelated = self.operation(json.dumps(dict(PEER, id="claim-two")), identity="claim-two")
        for stage in ("pending", "published"):
            with self.subTest(stage=stage):
                self.reset()
                with older_release():
                    journal = self.interrupted_apply(stage, self.operation(AMBIGUOUS["nested-conflicting"]))
                existed = self.target.exists()
                with self.assertRaisesRegex(BATCH.BatchError, "duplicate key"):
                    BATCH.recover(self.vault, journal.stem, self.config)
                self.assertEqual(self.target.exists(), existed)
                # Its dependencies are unknown, so other publication names the batch to roll back.
                if stage == "pending":
                    with self.assertRaisesRegex(BATCH.BatchError, journal.stem + ".*roll it back"):
                        self.inspect(unrelated)
                self.assertTrue(BATCH.rollback(self.vault, journal.stem, self.config)["rolledBack"])
                self.assertFalse(self.target.exists())
                self.inspect(unrelated)

    def test_valid_records_recover_and_roll_back(self):
        # Hand formatting and unknown fields: rollback restores these exact bytes.
        before = (json.dumps(dict(json.loads(CLAIM), extension={"b": 1, "a": [{"k": 1}, {"k": 2}]}), indent=4)
                  + "\n").encode()
        after = json.dumps(dict(json.loads(before), statement="A revised claim"))
        for stage in ("pending", "published"):
            for command in ("recover", "rollback"):
                with self.subTest(stage=stage, command=command):
                    self.reset()
                    self.target.write_bytes(before)
                    journal = self.interrupted_apply(stage, self.operation(after, before))
                    if command == "recover":
                        self.assertEqual(BATCH.recover(self.vault, journal.stem, self.config)["phase"], "complete")
                        self.assertEqual(self.target.read_bytes(), after.encode())
                        self.assertTrue(BATCH.recover(self.vault, journal.stem, self.config)["noop"])
                    else:
                        self.assertTrue(BATCH.rollback(self.vault, journal.stem, self.config)["rolledBack"])
                        self.assertEqual(self.target.read_bytes(), before)
                    self.assertEqual(set(wiki_evidence._ledger(self.vault)[0]), {"claim-one", "claim-peer"})


if __name__ == "__main__":
    unittest.main()
