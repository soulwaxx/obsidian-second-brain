"""Bounded neighbor reports over real scans and ledger snapshots of temporary vaults.

``--measure`` instead times a synthetic 1,000-page vault (not part of the tests).
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import platform
import resource
import statistics
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import evidence_impact
import evidence_ledger as ledger
import evidence_neighbors
import maintenance
import wiki_evidence


def write_page(vault, name, body="Text.", **meta):
    path = vault / "wiki" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    # JSON values are YAML flow values.
    front = "".join(f"{key.replace('_dash_', '-')}: {json.dumps(value)}\n" for key, value in {"type": "Note", **meta}.items())
    path.write_text(f"---\n{front}---\n{body}\n", encoding="utf-8")


def write_record(vault, record):
    path = vault / ledger.record_path(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return record


def snapshot(vault):
    records = wiki_evidence._ledger(vault)[0]
    pages, hashes = maintenance.scan(vault, include_links=False, strict_metadata=True)
    return records, pages, dict(hashes)


def depends(*targets):
    return {"x_dash_evidence_dash_dependencies": list(targets)}


class NeighborsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()

    def page(self, name, body="Text.", **meta):
        write_page(self.vault, name, body, **meta)

    def record(self, record):
        return write_record(self.vault, record)

    def run_neighbors(self, seed="seed", **kwargs):
        if "page_id" not in kwargs:
            kwargs.setdefault("page", f"wiki/{seed}.md")
        return evidence_neighbors.neighbors(self.vault, *snapshot(self.vault), **kwargs)

    @staticmethod
    def names(result):
        return [item["page"][5:-3] for item in result["items"]]

    @staticmethod
    def edges(result, name):
        item = next(item for item in result["items"] if item["page"] == f"wiki/{name}.md")
        return [(edge["kind"], edge["direction"], edge["via"][5:-3]) for edge in item["edges"]]

    def test_every_directed_kind_and_direction(self):
        self.page("seed", "[out](./link-out.md)", superseded_by="super-out.md",
                  **depends({"page": "wiki/dep-out.md"}))
        self.page("link-in", "[[seed]]")
        self.page("link-out")
        self.page("dep-out")
        self.page("dep-in", **depends({"page": "wiki/seed.md"}))
        self.page("super-out")
        self.page("super-in", superseded_by="/seed.md")
        both = self.run_neighbors()
        self.assertEqual(self.names(both), ["dep-in", "dep-out", "link-in", "link-out", "super-in", "super-out"])
        expected = {"link": ("link-in", "link-out"), "dependency": ("dep-in", "dep-out"),
                    "supersession": ("super-in", "super-out")}
        for kind, (incoming, outgoing) in expected.items():
            self.assertEqual(self.edges(both, incoming), [(kind, "in", "seed")])
            self.assertEqual(self.edges(both, outgoing), [(kind, "out", "seed")])
            self.assertEqual(self.names(self.run_neighbors(kinds=[kind])), [incoming, outgoing])
            self.assertEqual(self.names(self.run_neighbors(kinds=[kind], direction="in")), [incoming])
            self.assertEqual(self.names(self.run_neighbors(kinds=[kind], direction="out")), [outgoing])
        self.assertEqual(self.names(self.run_neighbors(direction="in")), ["dep-in", "link-in", "super-in"])
        self.assertEqual(self.names(self.run_neighbors(direction="out")), ["dep-out", "link-out", "super-out"])
        item = both["items"][0]
        self.assertEqual((item["distance"], item["status"], item["omittedEdges"]), (1, None, 0))
        self.assertEqual(item["contentHash"], snapshot(self.vault)[2]["wiki/dep-in.md"])
        self.assertIn("not support", both["scope"])
        self.assertFalse(both["truncated"])

    def test_several_edges_one_neighbor_status_frontmatter_and_aliases(self):
        self.page("seed", "[[Other name]] [again](other.md)", related=["[rel](./third.md)"],
                  **depends({"page": "wiki/other.md"}))
        self.page("other", "[[seed]]", aliases=["Other name"], status="draft")
        self.page("third", status=3)
        result = self.run_neighbors()
        self.assertEqual(self.names(result), ["other", "third"])
        self.assertEqual(self.edges(result, "other"), [("link", "in", "seed"), ("link", "out", "seed"),
                                                       ("dependency", "out", "seed")])
        self.assertEqual([item["status"] for item in result["items"]], ["draft", None])
        self.assertEqual(self.edges(result, "third"), [("link", "out", "seed")])
        with mock.patch.object(evidence_neighbors, "MAX_NEIGHBOR_EDGES", 1):
            clipped = self.run_neighbors()
        self.assertEqual((len(clipped["items"][0]["edges"]), clipped["items"][0]["omittedEdges"]), (1, 2))
        self.assertTrue(clipped["truncated"])

    def test_evidence_through_claims_sources_and_reconciliations(self):
        source = self.record(ledger.make_source("https://example.test/a", b"a"))
        other = self.record(ledger.make_source("https://example.test/b", b"b"))
        baseline_source = self.record(ledger.make_source("local:root-one/file.txt", b"c"))
        self.record(ledger.make_claim("claim-one", "Statement", contradictions=[other["id"]]))
        asset = self.record(ledger.make_asset("asset-one", "root-one", "file.txt"))

        def baseline(name, source_record):
            return self.record(ledger.make_baseline(f"wiki/{name}.md", asset["id"], [{
                "observationId": "observation-" + "0" * 24, "sourceId": source_record["id"],
                "contentHash": source_record["contentHash"], "pageHash": "sha256:" + "0" * 64,
                "pageBatchId": "batch-one", "reconciledAt": "2026-01-02T00:00:00Z", "outcome": "updated"}]))

        self.page("seed", claims=["claim-one"], sources=[{"id": source["id"]}, {"id": "local-label"}])
        self.page("by-claim", claims=["claim-one"])
        self.page("by-source", sources=[{"id": source["id"]}])
        self.page("by-dependency", **depends({"source": source["id"]}))
        self.page("by-contradiction", sources=[{"id": other["id"]}])
        for direction in ("in", "out", "both"):
            result = self.run_neighbors(direction=direction)
            self.assertEqual(self.names(result), ["by-claim", "by-contradiction", "by-dependency", "by-source"])
        self.assertEqual(self.edges(result, "by-source"), [("evidence", "undirected", "seed")])
        records = {item["page"][5:-3]: [edge["record"] for edge in item["edges"]] for item in result["items"]}
        self.assertEqual(records, {"by-claim": ["claim-one", other["id"]], "by-contradiction": [other["id"]],
                                   "by-dependency": [source["id"]], "by-source": [source["id"]]})
        self.assertEqual(self.run_neighbors(kinds=["link", "dependency", "supersession"])["items"], [])

        first, second = baseline("left", baseline_source), baseline("right", baseline_source)
        self.page("left")
        self.page("right")
        self.page("reader", sources=[{"id": baseline_source["id"]}])
        result = self.run_neighbors("left")
        self.assertEqual(self.names(result), ["reader", "right"])
        right = result["items"][1]["edges"]
        self.assertEqual([edge["record"] for edge in right], ["asset-one", baseline_source["id"]])
        self.assertEqual(right[0]["reconciliations"], sorted([first["id"], second["id"]]))
        self.assertEqual(result["items"][0]["edges"][0]["reconciliations"], [first["id"]])

    def test_missing_and_ambiguous_targets_are_counted(self):
        self.page("seed", "[gone](./gone.md) [[twin]] [[nothing]]", superseded_by="gone.md",
                  claims=["claim-absent"], sources=[{"id": "source-" + "1" * 24}],
                  **depends({"page": "wiki/gone.md"}, {"page": "wiki/x.md", "pageId": "dup"}))
        self.page("a/twin")
        self.page("b/twin")
        self.page("one", x_dash_page_dash_id="dup")
        self.page("two", x_dash_page_dash_id="dup")
        result = self.run_neighbors()
        self.assertEqual(result["items"], [])
        self.assertEqual(result["unresolved"], {
            "link": {"missing": 2, "ambiguous": 1}, "dependency": {"missing": 1, "ambiguous": 1},
            "supersession": {"missing": 1, "ambiguous": 0}, "evidence": {"missing": 2, "ambiguous": 0}})
        with self.assertRaisesRegex(ValueError, "ambiguous page ID"):
            self.run_neighbors(page_id="dup")
        with self.assertRaisesRegex(ValueError, "ambiguous page ID"):
            self.run_neighbors("one")
        for arguments in ({"page": "wiki/gone.md"}, {"page_id": "absent"}):
            with self.assertRaisesRegex(ValueError, "page not found"):
                self.run_neighbors(**arguments)

    def test_moved_page_follows_its_id_like_impact(self):
        self.page("moved", x_dash_page_dash_id="note")
        self.page("old", x_dash_page_dash_id="replacement")
        self.page("seed", **depends({"page": "wiki/old.md", "pageId": "note"}))
        self.page("second", **depends({"page": "wiki/seed.md"}))
        self.page("fallback", **depends({"page": "wiki/moved.md", "pageId": "retired"}))
        self.page("plain", **depends({"page": "wiki/fallback.md", "pageId": "retired-too"}))
        result = self.run_neighbors(page_id="note", kinds=["dependency"], depth=3)
        self.assertEqual((result["seed"]["page"], result["seed"]["pageId"]), ("wiki/moved.md", "note"))
        self.assertEqual([(item["page"], item["distance"]) for item in result["items"]],
                         [("wiki/seed.md", 1), ("wiki/second.md", 2)])
        self.assertEqual(result["items"][0]["edges"][0]["resolution"], "moved")
        self.assertEqual(self.run_neighbors("old", kinds=["dependency"])["items"], [])
        # moved.md carries an ID, so a vanished ID does not fall back to its path.
        self.assertEqual(self.run_neighbors("fallback", kinds=["dependency"], direction="out")["items"], [])
        self.assertEqual(self.run_neighbors("plain", kinds=["dependency"])["items"][0]["edges"][0]["resolution"],
                         "missing")
        _, pages, hashes = snapshot(self.vault)
        for name in pages:
            impact = evidence_impact.impact(pages, hashes, page=name, depth=3)["items"]
            found = self.run_neighbors(name[5:-3], kinds=["dependency"], direction="in", depth=3)["items"]
            self.assertEqual(sorted((i["distance"], i["page"]) for i in impact),
                             [(i["distance"], i["page"]) for i in found])

    def test_links_in_code_examples_are_ignored(self):
        self.page("seed", "```\n[[fenced]]\n```\n\n    [indented](./indented.md)\n\n`[[inline]]` "
                          "<!-- [[comment]] -->\n[[real]]", related=["`[c](./coded.md)`"])
        for name in ("fenced", "indented", "inline", "comment", "real", "coded"):
            self.page(name)
        result = self.run_neighbors()
        self.assertEqual(self.names(result), ["real"])
        self.assertEqual(result["unresolved"]["link"], {"missing": 0, "ambiguous": 0})

    def test_self_references_and_cycles(self):
        self.record(ledger.make_claim("claim-one", "Statement"))
        self.page("seed", "[[seed]] [here](#top) [[next]]", claims=["claim-one"], superseded_by="seed.md",
                  **depends({"page": "wiki/seed.md"}))
        self.page("next", "[[last]]")
        self.page("last", "[[seed]] [[next]]")
        result = self.run_neighbors(direction="out", depth=3)
        self.assertEqual([(item["page"], item["distance"]) for item in result["items"]],
                         [("wiki/next.md", 1), ("wiki/last.md", 2)])
        self.assertFalse(result["depthTruncated"])
        self.assertEqual(self.names(self.run_neighbors(depth=3)), ["last", "next"])

    def test_depth_limit_and_invalid_arguments(self):
        self.page("seed", "[[a]] [[b]]")
        self.page("a", "[[c]]")
        self.page("b")
        self.page("c", "[[d]]")
        self.page("d", "[[e]]")
        self.page("e")
        for depth, names, deeper in ((1, ["a", "b"], True), (2, ["a", "b", "c"], True),
                                     (3, ["a", "b", "c", "d"], True)):
            result = self.run_neighbors(depth=depth, direction="out")
            self.assertEqual((self.names(result), result["depthTruncated"], result["limitTruncated"]),
                             (names, deeper, False))
            self.assertEqual(result["truncated"], deeper)
        self.assertFalse(self.run_neighbors("c", depth=2, direction="out")["depthTruncated"])
        self.assertEqual(self.run_neighbors()["depth"], 1)
        limited = self.run_neighbors(limit=1, depth=2)
        self.assertEqual((self.names(limited), limited["total"], limited["limitTruncated"]), (["a"], 3, True))
        records, pages, hashes = snapshot(self.vault)
        for arguments in ({"depth": 0}, {"depth": 4}, {"depth": True}, {"limit": 0}, {"limit": 101},
                          {"direction": "up"}, {"kinds": []}, {"kinds": "link"}, {"kinds": ["tag"]},
                          {"page_id": "x"}, {"page": None}, {"page": "../bad"}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                evidence_neighbors.neighbors(self.vault, records, pages, hashes, **{"page": "wiki/seed.md", **arguments})

    def test_shared_claim_and_hub_are_capped(self):
        self.record(ledger.make_claim("claim-common", "Everybody says this"))
        cap = evidence_neighbors.MAX_GROUP
        for number in range(cap):
            self.page(f"member{number:03}", claims=["claim-common"])
        self.page("seed", "[[hub]]", claims=["claim-common"])
        self.page("hub", " ".join(f"[[leaf{number:03}]]" for number in range(cap + 1)))
        for number in range(cap + 1):
            self.page(f"leaf{number:03}")
        result = self.run_neighbors(depth=3)
        self.assertEqual(self.names(result), ["hub"])
        self.assertEqual(result["skippedGroups"], [{"page": "wiki/hub.md", "pages": cap + 2},
                                                   {"record": "claim-common", "pages": cap + 1}])
        self.assertEqual((result["skippedGroupCount"], result["truncated"], result["limitTruncated"]),
                         (2, True, False))
        # The seed itself is always expanded; only the output limit applies.
        hub = self.run_neighbors("hub", limit=100)
        self.assertEqual((hub["total"], hub["skippedGroupCount"]), (cap + 2, 0))
        (self.vault / "wiki/member000.md").unlink()
        self.assertEqual(self.run_neighbors(kinds=["evidence"])["total"], cap - 1)

    def test_oversized_record_at_the_final_depth_is_reported(self):
        cap = evidence_neighbors.MAX_GROUP
        self.record(ledger.make_claim("claim-common", "Everybody says this"))
        self.page("seed", "[[edge]]")
        self.page("edge", claims=["claim-common"])
        for number in range(cap - 1):
            self.page(f"member{number:03}", claims=["claim-common"])
        for extra in (False, True):
            if extra:
                self.page("one-more", claims=["claim-common"])
            with self.subTest(oversized=extra):
                result = self.run_neighbors()
                self.assertEqual(self.names(result), ["edge"])
                self.assertEqual((result["truncated"], result["depthTruncated"]), (True, True))
        result = self.run_neighbors(depth=2)
        self.assertEqual((result["depthTruncated"], result["skippedGroups"]),
                         (False, [{"record": "claim-common", "pages": cap + 1}]))
        # Nothing further exists when every member was already reached another way.
        self.page("seed", "[[edge]] [[one-more]] " + " ".join(f"[[member{number:03}]]" for number in range(cap - 1)))
        self.assertFalse(self.run_neighbors()["depthTruncated"])

    def test_unresolved_leaves_out_pages_that_were_not_expanded(self):
        self.page("seed", "[[hub]] [[small]] [[dead-seed]]")
        self.page("small", "[[dead-small]]")
        self.page("hub", "[[dead-one]] [[dead-two]] " + " ".join(
            f"[[leaf{number:03}]]" for number in range(evidence_neighbors.MAX_GROUP + 1)))
        for number in range(evidence_neighbors.MAX_GROUP + 1):
            self.page(f"leaf{number:03}")
        self.assertEqual(self.run_neighbors()["unresolved"]["link"]["missing"], 1)
        result = self.run_neighbors(depth=2)
        self.assertEqual([group["page"] for group in result["skippedGroups"]], ["wiki/hub.md"])
        self.assertEqual(result["unresolved"]["link"]["missing"], 2)

    def test_supporting_source_and_latest_reconciliation(self):
        old, new, support = (self.record(ledger.make_source(f"local:root-one/{name}.txt", name.encode()))
                             for name in ("old", "new", "support"))
        self.record(ledger.make_claim("claim-one", "Statement", support=[support["id"]]))
        asset = self.record(ledger.make_asset("asset-one", "root-one", "file.txt"))
        self.record(ledger.make_baseline("wiki/tracked.md", asset["id"], [{
            "observationId": "observation-" + str(number) * 24, "sourceId": source["id"],
            "contentHash": source["contentHash"], "pageHash": "sha256:" + "0" * 64, "pageBatchId": f"batch-{number}",
            "reconciledAt": f"2026-01-0{number}T00:00:00Z", "outcome": "updated"}
            for number, source in ((1, old), (2, new))]))
        self.page("seed", claims=["claim-one"])
        self.page("tracked")
        for name, source in (("cites-support", support), ("cites-old", old), ("cites-new", new)):
            self.page(name, sources=[{"id": source["id"]}])
        self.assertEqual(self.names(self.run_neighbors()), ["cites-support"])
        self.assertEqual(self.names(self.run_neighbors("tracked")), ["cites-new"])

    def test_resource_caps(self):
        self.page("seed", "[[next]]", **depends({"page": "wiki/next.md"}))
        self.page("next")
        for name, value, message in (("MAX_PAGES", 1, "page limit"), ("MAX_EDGES", 1, "edge limit"),
                                     ("MAX_RESULT_BYTES", 100, "output size limit")):
            with self.subTest(name=name), mock.patch.object(evidence_neighbors, name, value), \
                    self.assertRaisesRegex(ValueError, message):
                self.run_neighbors()
        with mock.patch.object(evidence_neighbors.review_pairs, "MAX_LINK_WORK", 1):
            with self.assertRaisesRegex(ValueError, "link scan work limit"):
                self.run_neighbors()
            self.assertEqual(self.names(self.run_neighbors(kinds=["dependency"])), ["next"])

    def test_invalid_dependency_names_the_page(self):
        self.page("seed")
        self.page("bad", **depends({"page": "../x"}))
        with self.assertRaisesRegex(ValueError, r"wiki/bad\.md: invalid evidence dependencies"):
            self.run_neighbors()
        self.assertEqual(self.run_neighbors(kinds=["link"])["items"], [])

    def test_deterministic_read_only_and_no_io(self):
        source = self.record(ledger.make_source("https://example.test/a", b"a"))
        self.page("seed", "[[b]] [[a]]", sources=[{"id": source["id"]}])
        self.page("b", sources=[{"id": source["id"]}])
        self.page("a", "[[seed]]")

        def files():
            return {path: (path.read_bytes() if path.is_file() else None, path.stat().st_mtime_ns)
                    for path in (self.vault, *self.vault.rglob("*"))}

        before = files()
        records, pages, hashes = snapshot(self.vault)
        inputs = copy.deepcopy((records, pages, hashes))
        refuse = AssertionError("neighbors must not touch files")
        with mock.patch("os.open", side_effect=refuse), mock.patch("builtins.open", side_effect=refuse), \
                mock.patch("io.open", side_effect=refuse):
            first = evidence_neighbors.neighbors(self.vault, records, pages, hashes, page="wiki/seed.md", depth=2)
        self.assertEqual((records, pages, hashes), inputs)
        self.assertEqual(files(), before)
        second = evidence_neighbors.neighbors(
            self.vault, dict(reversed(list(records.items()))), dict(reversed(list(pages.items()))), hashes,
            page="wiki/seed.md", depth=2)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))


def measurement_vault(vault, count=1000):
    """Four links, one dependency and one claim per page; claims are shared by 20 pages."""
    for number in range(count // 20):
        source = write_record(vault, ledger.make_source(f"https://example.test/{number}", str(number).encode()))
        write_record(vault, ledger.make_claim(f"claim-{number:03}", "Synthetic statement", support=[source["id"]]))
    (vault / "wiki").mkdir(exist_ok=True)
    prose = "Synthetic operational notes about reliability and follow-up actions. " * 12
    for n in range(count):
        links = " ".join(f"[[page{(n + step) % count:04}]]" for step in (1, 7, 31))
        write_page(vault, f"page{n:04}", f"# Record {n}\n\n{prose}\n\n{links} [next](./page{(n + 101) % count:04}.md)",
                   x_dash_page_dash_id=f"id-{n}", claims=[f"claim-{n // 20:03}"],
                   **depends({"page": f"wiki/page{(n + 3) % count:04}.md", "pageId": f"id-{(n + 3) % count}"}))


def measure(depth):
    """One process per depth, so peak RSS belongs to that depth alone."""
    with tempfile.TemporaryDirectory() as temp:
        vault = Path(temp).resolve()
        child = os.fork()  # fixture generation stays out of the measured peak
        if not child:
            measurement_vault(vault)
            os._exit(0)
        if os.waitpid(child, 0)[1]:
            raise SystemExit("fixture generation failed")

        def run():
            start = time.perf_counter()
            records, pages, hashes = snapshot(vault)
            scanned = time.perf_counter()
            result = evidence_neighbors.neighbors(vault, records, pages, hashes, page="wiki/page0000.md", depth=depth)
            end = time.perf_counter()
            return end - start, end - scanned, result

        run()  # warm the file cache
        runs = [run() for _ in range(5)]
        result = runs[-1][2]
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(json.dumps({
            "depth": depth, "pages": 1000, "python": platform.python_version(), "platform": platform.platform(),
            "medianSeconds": round(statistics.median(run[0] for run in runs), 3),
            "medianNeighborSeconds": round(statistics.median(run[1] for run in runs), 3),
            "peakRssMiB": round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1),
            "total": result["total"], "items": len(result["items"]),
            "outputBytes": len(json.dumps(result, sort_keys=True).encode()),
        }))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--measure"]:
        measure(int(sys.argv[2]))
    else:
        unittest.main()
