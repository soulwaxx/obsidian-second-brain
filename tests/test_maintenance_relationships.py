"""Standalone tests for explicit relationship advisories."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintenance_relationships as relationships


def page(records=None, links=()):
    meta = {} if records is None else {"x-osb-relationships": records}
    return {"text": "", "body": "", "meta": meta, "links": list(links), "missing": 0}


def edge(kind, target):
    return {"type": kind, "target": target}


class RelationshipTests(unittest.TestCase):
    def test_explicit_inverses_and_one_way(self):
        pages = {
            "wiki/a.md": page([edge("broader", "wiki/b.md"), edge("references", "wiki/c.md")]),
            "wiki/b.md": page([edge("narrower", "wiki/a.md"), edge("related", "wiki/c.md")]),
            "wiki/c.md": page([edge("related", "wiki/b.md")]),
        }
        self.assertEqual(list(relationships.findings(pages)), [])

    def test_uppercase_extension_and_exact_case_lookup(self):
        pages = {"wiki/a.md": page([edge("related", "wiki/B.MD")]),
                 "wiki/B.MD": page([edge("related", "wiki/a.md")])}
        self.assertEqual(list(relationships.findings(pages)), [])
        pages["wiki/a.md"] = page([edge("related", "wiki/b.md")])
        self.assertEqual([(r["page"], r["code"]) for r in relationships.findings(pages)],
                         [("wiki/B.MD", "relationship-missing-inverse"),
                          ("wiki/a.md", "relationship-missing-target")])

    def test_links_do_not_supply_inverse_or_create_relationships(self):
        pages = {"wiki/a.md": page([edge("broader", "wiki/b.md")], ["wiki/b.md"]),
                 "wiki/b.md": page(links=["wiki/a.md"]),
                 "wiki/c.md": page(links=["wiki/a.md"])}
        result = list(relationships.findings(pages))
        self.assertEqual([(r["page"], r["code"]) for r in result],
                         [("wiki/a.md", "relationship-missing-inverse")])

    def test_invalid_unknown_and_missing(self):
        records = [edge("invented", "wiki/b.md"), edge([], "wiki/b.md"),
                   edge("related", "../b.md"), edge("related", "wiki/../b.md"),
                   edge("related", "wiki/missing.md"), {"type": "related"}, None]
        pages = {"wiki/a.md": page(records), "wiki/b.md": page("bad")}
        result = list(relationships.findings(pages))
        self.assertEqual({(r["page"], r["code"]) for r in result}, {
            ("wiki/a.md", "relationship-unknown-type"),
            ("wiki/a.md", "relationship-invalid-target"),
            ("wiki/a.md", "relationship-missing-target"),
            ("wiki/a.md", "relationship-invalid-metadata"),
            ("wiki/b.md", "relationship-invalid-metadata"),
        })
        for item in result:
            self.assertEqual(set(item), {"page", "type", "severity", "code", "message"})
            self.assertEqual(item["type"], "relationship")
            self.assertEqual(item["severity"], "warning")
            self.assertLess(len(item["message"]), 200)
            self.assertNotIn("invented", item["message"])

    def test_duplicate_edges_and_issue_limit(self):
        pages = {"wiki/a.md": page([edge("related", "wiki/b.md")] * 1000 +
                                   [edge("unknown", "secret")] * 1000),
                 "wiki/b.md": page()}
        result = list(relationships.findings(pages))
        self.assertEqual([r["code"] for r in result],
                         ["relationship-missing-inverse", "relationship-unknown-type"])
        self.assertEqual(result, list(relationships.findings(dict(reversed(list(pages.items()))))))

    def test_wrong_inverse_and_missing_target_do_not_create_more_findings(self):
        pages = {"wiki/a.md": page([edge("broader", "wiki/b.md"), edge("broader", "wiki/no.md")]),
                 "wiki/b.md": page([edge("references", "wiki/a.md")])}
        self.assertEqual([r["code"] for r in relationships.findings(pages)],
                         ["relationship-missing-inverse", "relationship-missing-target"])


if __name__ == "__main__":
    unittest.main()
