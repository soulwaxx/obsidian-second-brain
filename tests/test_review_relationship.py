"""Tests for the pure missing-relationship suggestion heuristic."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review_relationship
import review_pairs


def page(name, text, links=()):
    return {"page": f"wiki/{name}.md", "text": text, "links": set(links),
            "metadata": {}, "readRef": {"page": f"wiki/{name}.md", "view": "current"}}


class RelationshipSuggestions(unittest.TestCase):
    def setUp(self):
        self.left = page("orchards", "Orchard pollination depends on bees.")
        self.right = page("bees", "POLLINATION in the orchard benefits blossoms.")

    def test_related_and_symmetric(self):
        reason = review_relationship.suggest(self.left, self.right)
        self.assertIsInstance(reason, str)
        self.assertEqual(reason, review_relationship.suggest(self.right, self.left))
        self.assertNotIn("orchard", reason.lower())

    def test_link_in_either_direction_suppresses_suggestion(self):
        for source, target in ((self.left, self.right), (self.right, self.left)):
            with self.subTest(source=source["page"]):
                source["links"].add(target["page"])
                self.assertIsNone(review_relationship.suggest(self.left, self.right))
                source["links"].clear()

    def test_unrelated_and_weak_or_generic_overlap(self):
        for text in ("Ocean currents carry plankton.", "Orchard harvesting uses ladders.",
                     "These pages include related sources and information."):
            with self.subTest(text=text):
                self.assertIsNone(review_relationship.suggest(self.left, page("other", text)))
        self.assertIsNone(review_relationship.suggest(
            page("a", "These pages include related sources and information."),
            page("b", "These pages include related sources and information.")))

    def test_same_page_and_unicode(self):
        self.assertIsNone(review_relationship.suggest(self.left, self.left))
        self.assertIsNotNone(review_relationship.suggest(
            page("a", "Jardín abejas flores"), page("b", "ABEJAS cuidan el jardín")))

    def test_passage_links_and_whole_page_suppression(self):
        left = page("a", "[[alpha]] [[charlie]]", {"wiki/alpha.md", "wiki/charlie.md"})
        right = page("b", "[[alpha]] [[charlie]]", {"wiki/alpha.md", "wiki/charlie.md"})
        self.assertIsNone(review_relationship.suggest(left, right))  # missing fields
        left["passageLinks"] = {"wiki/alpha.md", "wiki/charlie.md"}
        self.assertIsNone(review_relationship.suggest(left, right))  # one absent field
        right["passageLinks"] = {"wiki/alpha.md"}
        self.assertIsNone(review_relationship.suggest(left, right))  # one hub
        right["passageLinks"].add("wiki/charlie.md")
        self.assertIn("shared canonical", review_relationship.suggest(left, right))
        self.assertEqual(review_relationship.suggest(left, right),
                         review_relationship.suggest(right, left))
        for source, target in ((left, right), (right, left)):
            source["links"].add(target["page"])
            self.assertIsNone(review_relationship.suggest(left, right))
            source["links"].remove(target["page"])

    def test_real_provider_grounding_and_ambiguous_regression(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / "wiki"
            wiki.mkdir()
            def write(name, body, metadata=""):
                path = wiki / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("---\ntype: concept\n" + metadata + "---\n" + body, encoding="utf-8")
            def pair():
                return next(pair for pair in review_pairs.pairs(vault)
                            if [p["page"] for p in pair] == ["wiki/a.md", "wiki/b.md"])
            write("alpha.md", "", "aliases: [uniquealpha]\n")
            write("charlie.md", "", "aliases: [uniquecharlie]\n")
            for name in ("a.md", "b.md"):
                write(name, "[[wiki/alpha.md|x]] [[wiki/charlie.md|y]]\n")
            left, right = pair()
            self.assertEqual(left["passageLinks"], {"wiki/alpha.md", "wiki/charlie.md"})
            self.assertIn("shared canonical", review_relationship.suggest(left, right))

            write("b.md", "[[wiki/alpha.md|z]]\n" + " " * 3100 +
                  "\n[[wiki/charlie.md|w]]\n")
            left, right = pair()
            self.assertEqual(right["links"], {"wiki/alpha.md", "wiki/charlie.md"})
            self.assertEqual(right["passageLinks"], {"wiki/alpha.md"})
            self.assertIsNone(review_relationship.suggest(left, right))

            # Shared page-level links are from unambiguous aliases outside the
            # passage; basename links in the passage each have two targets.
            write("alpha.md", "")
            write("charlie.md", "")
            write("one/Twin.md", "", "aliases: [uniquealpha]\n")
            write("two/Twin.md", "")
            write("one/Another.md", "", "aliases: [uniquecharlie]\n")
            write("two/Another.md", "")
            for name in ("a.md", "b.md"):
                write(name, "[[Twin|x]] [[Another|y]]\n" +
                      " " * 3100 + "\n[[uniquealpha]] [[uniquecharlie]]\n")
            left, right = pair()
            self.assertEqual(left["links"], {"wiki/one/Twin.md", "wiki/one/Another.md"})
            self.assertEqual(right["links"], left["links"])
            self.assertEqual(left["passageLinks"], set())
            self.assertEqual(right["passageLinks"], set())
            self.assertIsNone(review_relationship.suggest(left, right))

    def test_does_not_mutate_input(self):
        before = (self.left.copy(), self.right.copy())
        review_relationship.suggest(self.left, self.right)
        self.assertEqual((self.left, self.right), before)


if __name__ == "__main__":
    unittest.main()
