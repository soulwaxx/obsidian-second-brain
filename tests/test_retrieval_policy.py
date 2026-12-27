"""Contract of the per-page retrieval policy: parsing, fail-closed cases and write validation."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import retrieval_policy as policy

VALIDATE = policy._VALIDATOR


def page(line, body="Body.\n"):
    return f"---\ntype: concept\n{line}\n---\n\n# Title\n\n{body}"


class RetrievalPolicyTests(unittest.TestCase):
    def test_values_are_cumulative(self):
        expected = {"no-recall": (False, True, True), "no-search": (False, False, True), "withdrawn": (False, False, False)}
        self.assertEqual(tuple(expected), policy.POLICIES)
        for value, allowed in expected.items():
            source = page(f"x-osb-retrieval: {value}")
            self.assertEqual(policy.policy(source), value)
            self.assertEqual((policy.recallable(source), policy.discoverable(source), policy.readable(source)), allowed)

    def test_pages_without_a_declaration_are_unaffected(self):
        for source in ("", "Plain text.\n", page("status: draft"), "---\ntype: [broken\n---\nBody\n",
                       page("status: draft", body="Set `x-osb-retrieval: withdrawn` to exclude a page.\n"),
                       "Intro\n\n---\nx-osb-retrieval: withdrawn\n---\n",
                       page("# x-osb-retrieval: withdrawn"), "---\n# x-osb-retrieval: no-search\n---\n\nBody\n", page("description: about x-osb-retrieval"),
                       page("nested:\n  x-osb-retrieval: withdrawn")):
            with self.subTest(source=source):
                self.assertIsNone(policy.policy(source))
                self.assertFalse(policy.misdeclared(source))
                self.assertTrue(policy.recallable(source) and policy.discoverable(source) and policy.readable(source))

    def test_equivalent_spellings(self):
        for source in (page('"x-osb-retrieval": "no-search"'), page("x-osb-retrieval: no-search  # reason"),
                       page("x-osb-retrieval: no-search").replace("\n", "\r\n"),
                       page("x-osb-retrieval: no-search").replace("\n", "\r"), "\ufeff" + page("x-osb-retrieval: no-search")):
            with self.subTest(source=source):
                self.assertEqual(policy.policy(source), "no-search")

    def test_unusable_declarations_fail_closed(self):
        for source in (page("x-osb-retrieval: no-recal"), page("x-osb-retrieval:"), page("x-osb-retrieval: true"),
                       page("x-osb-retrieval: [no-recall]"), page("x-osb-retrieval: {a: b}"), page("x-osb-retrieval: No-Recall"),
                       page("X-OSB-Retrieval: no-recall"), page("x-osb-retrieval: no-recall\nX-osb-retrieval: no-recall"),
                       page("x-osb-retrieval: no-recall\nx-osb-retrieval: no-search"),
                       page("x-osb-retrieval: no-recall\nbroken: [1"), page("x-osb-retrieval: no-recall\nbad: !!int x"),
                       "---\ntype: concept\nx-osb-retrieval: no-recall\n\nUnclosed\n",
                       page("x-osb-retrieval: no-recall\ndeep: " + "[" * 5000)):
            with self.subTest(source=source[:80]):
                self.assertEqual(policy.policy(source), "withdrawn")
                self.assertTrue(policy.misdeclared(source))
        for source in (page("x-osb-retrieval: withdrawn"), page("x-osb-retrieval: no-search"), page("status: draft")):
            self.assertFalse(policy.misdeclared(source))

    def test_writes_validate_the_value(self):
        with tempfile.TemporaryDirectory() as directory:
            wiki = Path(directory) / "wiki"
            wiki.mkdir()
            path = wiki / "page.md"
            for line, valid in (("x-osb-retrieval: no-recall", True), ("x-osb-retrieval: no-search", True),
                                ("x-osb-retrieval: withdrawn", True), ("status: draft", True),
                                ("x-osb-retrieval: hidden", False), ("x-osb-retrieval:", False),
                                ("x-osb-retrieval: [withdrawn]", False), ("X-Osb-Retrieval: withdrawn", False)):
                with self.subTest(line=line):
                    path.write_text(page(line), encoding="utf-8")
                    result = VALIDATE.validate_file(path)
                    self.assertEqual(result["valid"], valid, result)
                    if not valid:
                        self.assertEqual([error["field"] for error in result["errors"]], ["x-osb-retrieval"])


if __name__ == "__main__":
    unittest.main()
