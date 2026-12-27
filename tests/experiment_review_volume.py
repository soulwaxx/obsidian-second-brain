"""Ranked review-volume evaluation on frozen synthetic labels; reports only, never a quality gate."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import review_pairs
import wiki_review

FIXTURE = ROOT / "tests/fixtures/review-volume"
TOP = (10, 20, 50, 100)
# Development projects; ranking must not be tuned on the labels of the others.
PROJECTS = ["tidewren", "papercairn"]


def paths(candidate):
    return tuple(ref["page"] for ref in candidate["evidence"])


class ReviewVolumeExperimentTests(unittest.TestCase):
    def test_existing_and_ranked_order(self):
        """Score only pairs whose two pages belong to the selected projects ("all": every pair)."""
        pages = json.loads((FIXTURE / "pages.json").read_text(encoding="utf-8"))
        projects = {path: yaml.safe_load(text.split("---", 2)[1]).get("project") for path, text in pages.items()}

        def selected(pair):
            return "all" in PROJECTS or all(projects[path] in PROJECTS for path in pair)

        # Unselected labels are dropped before any counting or printing.
        labels = {(row["kind"], tuple(row["pages"])): row["label"]
                  for row in json.loads((FIXTURE / "labels.json").read_text(encoding="utf-8"))
                  if selected(row["pages"])}
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            for path, text in pages.items():
                (vault / path).parent.mkdir(parents=True, exist_ok=True)
                (vault / path).write_text(text, encoding="utf-8")
            # The whole fixture is scanned so that corpus statistics stay realistic.
            stats = {}
            candidates = wiki_review.scan(vault, stats=stats)
            position = {tuple(sorted((a["page"], b["page"]))): i for i, (a, b) in enumerate(review_pairs.pairs(vault))}
        existing = sorted(candidates, key=lambda c: (position[paths(c)], wiki_review.KINDS.index(c["kind"])))
        ranked, summary = wiki_review.select(candidates, stats)

        report = {"projects": PROJECTS, "pages": len(pages), "candidatesAllProjects": len(candidates),
                  "pairLimitReached": summary["pairLimitReached"], "kinds": {}}
        for kind in (*wiki_review.KINDS, "all"):
            useful = {key for key, label in labels.items() if label == "useful" and kind in ("all", key[0])}
            row = {"labeledUseful": len(useful)}
            for name, order in (("existing", existing), ("ranked", ranked)):
                listed = [(c["kind"], paths(c)) for c in order if kind in ("all", c["kind"])]
                scoped = [key for key in listed if selected(key[1])]
                found = [labels.get(key, "not-useful") for key in scoped]
                if name == "existing":
                    row.update({"candidates": len(scoped), "useful": found.count("useful"),
                                "ambiguous": found.count("ambiguous"), "notUseful": found.count("not-useful"),
                                "missedUseful": sorted([k, *pair] for k, pair in useful - set(scoped))})
                # "scoped" counts positions among the selected pairs only; "whole" among every
                # candidate of this kind, which is what a --limit on the whole vault returns.
                row[name] = {"usefulInTopScoped": {k: sum(key in useful for key in scoped[:k]) for k in TOP},
                             "usefulInTopWhole": {k: sum(key in useful for key in listed[:k]) for k in TOP},
                             "ambiguousInTopScoped": {k: found[:k].count("ambiguous") for k in TOP}}
            report["kinds"][kind] = row
        print(json.dumps(report, indent=1))
        self.assertEqual({(c["kind"], paths(c)) for c in ranked},
                         {(c["kind"], paths(c)) for c in candidates})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects", nargs="+", default=PROJECTS,
                        help='project names from page frontmatter, or "all"')
    options, remaining = parser.parse_known_args()
    PROJECTS = options.projects
    unittest.main(argv=sys.argv[:1] + remaining)
