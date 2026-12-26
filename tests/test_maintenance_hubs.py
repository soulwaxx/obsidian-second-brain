"""Standalone tests for the pure hub advisory checks."""
from datetime import date, datetime, timezone
from pathlib import Path
import copy
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintenance_hubs


def page(meta, links=(), missing=0):
    return {"text": "private text", "body": "private body", "meta": meta,
            "links": list(links), "missing": missing}


class HubTests(unittest.TestCase):
    def test_newer_link_is_advisory_and_bounded(self):
        pages = {"wiki/hub.md": page({"type": "hub", "last_updated": "2026-01-01"}, ["wiki/a.md"]),
                 "wiki/a.md": page({"type": "note", "last_updated": "2026-01-02"})}
        before = copy.deepcopy(pages)
        result = list(maintenance_hubs.findings(pages))
        self.assertEqual(pages, before)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["code"], "hub-potentially-stale")
        self.assertEqual(set(result[0]), {"page", "type", "severity", "code", "message"})
        self.assertEqual((result[0]["page"], result[0]["type"], result[0]["severity"]),
                         ("wiki/hub.md", "hub", "info"))
        self.assertIn("Advisory", result[0]["message"])
        self.assertLess(len(result[0]["message"]), 200)
        self.assertNotIn("private", result[0]["message"])

    def test_dates_and_legacy_spelling(self):
        for hub, target, expected in [
            (date(2026, 1, 2), "2026-01-02T23:59:59-11:00", False),
            ("2026-01-02T23:00:00Z", datetime(2026, 1, 3, tzinfo=timezone.utc), True),
            ("2026-01-03", date(2026, 1, 2), False),
        ]:
            with self.subTest(hub=hub, target=target):
                pages = {"wiki/h.md": page({"type": "hub", "updated": hub}, ["wiki/t.md"]),
                         "wiki/t.md": page({"updated": target})}
                self.assertEqual(bool(list(maintenance_hubs.findings(pages))), expected)

    def test_missing_and_invalid_dates_do_not_assume_staleness(self):
        for value in (None, "2026-02-30", "2026-01-02T99:00:00Z", 123, "2026-01-02junk"):
            with self.subTest(value=value):
                pages = {"wiki/h.md": page({"type": "hub", "last_updated": value, "updated": "2020-01-01"}, ["wiki/t.md"]),
                         "wiki/t.md": page({"last_updated": "2026-01-02"})}
                self.assertEqual([x["code"] for x in maintenance_hubs.findings(pages)], ["hub-date-unavailable"])

    def test_missing_references_and_partial_dates(self):
        pages = {"wiki/h.md": page({"type": "hub", "last_updated": "2026-01-01"},
                                   ["wiki/a.md", "wiki/b.md", "wiki/unavailable.md"], 2),
                 "wiki/a.md": page({"last_updated": "2026-01-02"}),
                 "wiki/b.md": page({})}
        result = list(maintenance_hubs.findings(pages))
        self.assertEqual([x["code"] for x in result],
                         ["hub-missing-references", "hub-date-unavailable", "hub-potentially-stale"])
        self.assertTrue(all("Advisory" in x["message"] for x in result))
        self.assertEqual(result[0]["severity"], "warning")

    def test_authored_index_hubs_and_reserved_index_files(self):
        pages = {"wiki/section.md": page({"type": "index", "last_updated": "2026-01-01"},
                                          ["wiki/a.md"], 1),
                 "wiki/a.md": page({"last_updated": "2026-01-02"}),
                 "wiki/index.md": page({"type": "index"}, missing=1),
                 "wiki/sub/INDEX.MD": page({"type": "hub"}, missing=1),
                 "wiki/sub/index.md": page({"type": "index"}, missing=1),
                 "wiki/nonhub.md": page({"type": "note"}, missing=1)}
        result = list(maintenance_hubs.findings(pages))
        self.assertEqual([x["code"] for x in result],
                         ["hub-missing-references", "hub-potentially-stale"])
        self.assertTrue(all(x["page"] == "wiki/section.md" and x["type"] == "hub"
                            and "Advisory" in x["message"] for x in result))

    def test_only_hubs_self_links_and_deterministic_order(self):
        pages = {"wiki/z.md": page({"type": "hub"}, ["wiki/z.md"], 1),
                 "wiki/n.md": page({"type": "note"}, missing=1),
                 "wiki/a.md": page({"type": "hub"}, missing=1)}
        result = list(maintenance_hubs.findings(pages))
        self.assertEqual([x["page"] for x in result], ["wiki/a.md", "wiki/z.md"])
        self.assertTrue(all(x["code"] == "hub-missing-references" for x in result))


if __name__ == "__main__":
    unittest.main()
