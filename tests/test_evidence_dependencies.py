from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from evidence_dependencies import MAX_DEPENDENCIES, dependencies


class EvidenceDependenciesTests(unittest.TestCase):
    def test_optional_and_valid_entries(self):
        self.assertEqual(dependencies({"type": "note"}), [])
        self.assertEqual(dependencies({"x-evidence-dependencies": []}), [])
        items = [{"page": "wiki/research/one.md", "pageId": "Page-1", "hash": "a" * 64},
                 {"source": "source-" + "1" * 24}, {"page": "wiki/two.MD"}]
        result = dependencies({"x-evidence-dependencies": items})
        self.assertEqual(result, items)
        self.assertIsNot(result[0], items[0])

    def test_invalid_shapes_and_duplicate_targets(self):
        source = "source-" + "a" * 24
        invalid = [None, [], {"x-evidence-dependencies": None},
                   {"x-evidence-dependencies": {}},
                   *({"x-evidence-dependencies": [item]} for item in [None, {}, "wiki/a.md",
                       {"pageId": "a"}, {"page": "wiki/a.md", "source": source},
                       {"source": source, "hash": "a" * 64}, {"source": "source-X"},
                       {"page": "wiki/a.md", "other": 1}, {"page": "wiki/a.md", "pageId": None},
                       {"page": "wiki/a.md", "pageId": "bad id"},
                       {"page": "wiki/a.md", "hash": "sha256:" + "a" * 64},
                       {"page": "wiki/a.md", "hash": "A" * 64},
                       {"page": "wiki/a.md", "hash": None}]),
                   {"x-evidence-dependencies": [{"source": source}, {"source": source}]},
                   {"x-evidence-dependencies": [{"page": "wiki/a.md"}, {"page": "wiki/a.md", "hash": "a" * 64}]},
                   {"x-evidence-dependencies": [{"page": "wiki/a.md", "pageId": "id"}, {"page": "wiki/b.md", "pageId": "id"}]}]
        for meta in invalid:
            with self.subTest(meta=meta), self.assertRaisesRegex(ValueError, "^invalid evidence dependencies$"):
                dependencies(meta)

    def test_unsafe_or_ineligible_paths(self):
        paths = [None, "wiki", "/wiki/a.md", "wiki/../a.md", "wiki/./a.md", "wiki//a.md",
                 "wiki\\a.md", "wiki/.hidden/a.md", "wiki/index.md", "wiki/a/log.md",
                 "wiki/_plan.md", "wiki/a.txt", "wiki/a\n.md", "wiki/a\x7f.md",
                 "wiki/" + "x" * 1024 + ".md", "wiki/" + "a/" * 33 + "a.md"]
        for page in paths:
            with self.subTest(page=page), self.assertRaisesRegex(ValueError, "^invalid evidence dependencies$"):
                dependencies({"x-evidence-dependencies": [{"page": page}]})

    def test_cap(self):
        items = [{"page": f"wiki/{n}.md"} for n in range(MAX_DEPENDENCIES + 1)]
        self.assertEqual(len(dependencies({"x-evidence-dependencies": items[:-1]})), MAX_DEPENDENCIES)
        with self.assertRaises(ValueError):
            dependencies({"x-evidence-dependencies": items})


if __name__ == "__main__":
    unittest.main()
