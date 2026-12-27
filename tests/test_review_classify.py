"""Tests for the optional, evidence-bound classification boundary."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review_classify as review


def candidate(identity="a", evidence="hash-a"):
    return {"id": identity, "evidenceHash": evidence, "kind": "duplicate",
            "reason": "review", "evidence": [{"page": "wiki/a.md"}]}


def record(identity="a", evidence="hash-a", label="relevant"):
    return {"id": identity, "evidenceHash": evidence, "label": label}


class ClassificationTests(unittest.TestCase):
    def test_opt_in_and_abstention_preserve_order_and_inputs(self):
        candidates = [candidate(), candidate("b", "hash-b"), candidate("c", "hash-c")]
        original = copy.deepcopy(candidates)
        self.assertEqual(review.classify(candidates, None), candidates)
        result = review.classify(candidates, json.dumps([record("b", "hash-b", "abstain"), record()]))
        self.assertEqual([x.get("classification") for x in result], ["relevant", "abstain", None])
        self.assertEqual(candidates, original)
        self.assertIsNot(result[0], candidates[0])
        self.assertEqual(review.classify(candidates, [record(label="irrelevant")])[0]["classification"], "irrelevant")

    def test_stale_unknown_and_duplicates_refuse_all(self):
        for records in ([record(evidence="old")], [record("missing")], [record(), record()]):
            with self.subTest(records=records), self.assertRaises(ValueError):
                review.classify([candidate()], records)
        with self.assertRaises(ValueError):
            review.classify([candidate(), candidate()], [])
        with self.assertRaises(ValueError):
            review.classify([{**candidate(), "classification": "relevant"}], None)

    def test_schema_and_strict_json(self):
        inputs = ['[{"id":"a","id":"b","evidenceHash":"hash-a","label":"relevant"}]',
                  '[NaN]', '{"classifications":[]}', '[', '[{"id":"a"}]',
                  [dict(record(), explanation="invented")], [record(label="maybe")],
                  [record(identity=[])], [record(evidence="")], [record(label=[])]]
        for value in inputs:
            with self.subTest(value=value), self.assertRaises(ValueError):
                review.classify([candidate()], value)

    def test_limits(self):
        for value in (" " * (review.MAX_BYTES + 1), [record()] * (review.MAX_CLASSIFICATIONS + 1),
                      [record(identity="x" * (review.MAX_ID_LENGTH + 1))],
                      [record(label="x" * review.MAX_BYTES)]):
            with self.subTest(kind=type(value)), self.assertRaises(ValueError):
                review.classify([candidate()], value)


if __name__ == "__main__":
    unittest.main()
