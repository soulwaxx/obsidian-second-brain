#!/usr/bin/env python3
"""Per-page retrieval policy in the lexical index, explicit search and automatic recall (offline)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import auto_recall  # noqa: E402
import retrieval_policy  # noqa: E402
import wiki_lifecycle  # noqa: E402
from module_loading import load_source  # noqa: E402

CLI = load_source("policy_search_cli", str(ROOT / "scripts/obsidian-second-brain.py"))
B = CLI.INDEX_MODULE
HIDDEN = ("no-search", "withdrawn")
DATE = "2026-01-05"
QUERY = "quokka gateway"
DATED = f"{QUERY} {DATE}"
MARKER = "zyzzyva"


def text(body, policy=None, *, extra="", title="Note"):
    declared = f"x-osb-retrieval: {policy}\n" if policy else ""
    return f"---\ntype: note\n{declared}{extra}---\n\n# {title}\n\n## {DATE}\n\n{body}\n"


VISIBLE = text("quokka gateway visible evidence.")
# Repeated query words make the page outrank VISIBLE.
SECRET = f"quokka gateway quokka gateway quokka gateway {MARKER}."


class PolicySearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Path(temp.name).resolve()
        (self.vault / "wiki").mkdir()
        self.index = self.vault / B.DEFAULT_INDEX

    def page(self, rel, source):
        path = self.vault / "wiki" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def fillers(self, count=40):
        for number in range(count):
            self.page(f"filler-{number}.md", text("unrelated telescope astronomy."))

    def build(self, *, blind=False):
        """``blind`` indexes excluded pages too, so only the live check can keep them out of fresh results."""
        if blind:
            with mock.patch.object(retrieval_policy, "discoverable", return_value=True):
                B.build(self.vault)
        else:
            B.build(self.vault)

    def fixture(self, state, value, **pages):
        """Write VISIBLE plus a page that declares ``value``, indexed in the given way."""
        self.page("visible.md", VISIBLE)
        hidden = text(SECRET, value)
        if state == "stale":  # the policy arrives after the index was built
            self.page("secret.md", text(SECRET))
            self.build()
            self.page("secret.md", hidden)
        else:
            self.page("secret.md", hidden)
            self.build(blind=state == "blind")

    def semantic(self, *rels, sources=None):
        """Stand-in for the semantic cache: one chunk per page, holding ``sources`` or the live text."""
        def candidates(query, vault, *args, **kwargs):
            found = []
            for rel in rels:
                source = (sources or {}).get(rel) or B.projection.read_source(vault / rel)
                found.append((rel, 0.9, 0, {"source": source, "displaySource": source, "start": 0,
                                            "end": len(source), "text": source}))
            return found
        return mock.patch.object(CLI.RETRIEVAL_MODULE, "semantic_candidates", side_effect=candidates)

    def search(self, path, limit=10, query=QUERY):
        if path == "current":
            return CLI.search(self.vault, query, limit, hybrid=False)
        if path == "dated":
            return CLI.search(self.vault, f"{query} {DATE}", limit, hybrid=False)
        if path == "filtered":
            return CLI.search(self.vault, query, limit, hybrid=False, filters={"type": "note"})
        if path == "filtered-dated":
            return CLI.search(self.vault, f"{query} {DATE}", limit, hybrid=False, filters={"type": "note"})
        # The secret page is either a semantic member or a lexical-only member of the fused list.
        rels = ["wiki/visible.md"] + (["wiki/secret.md"] if path == "hybrid-semantic" else [])
        with self.semantic(*rels):
            return CLI.search(self.vault, query, limit, hybrid=True)

    PATHS = ("current", "dated", "filtered", "filtered-dated", "hybrid-semantic", "hybrid-lexical")

    def paths_of(self, response):
        return [item["path"] for item in response["results"]]

    def test_index_bytes_hold_nothing_of_excluded_pages(self):
        secret = f"{MARKER} vexilCrumhorn東京 quokka"
        self.page("visible.md", VISIBLE)
        self.page("quiet.md", text("numbat", "no-recall"))
        for policy in (None, None, "excluded"):  # both sidecar slots hold the text before the pages are excluded
            for name, value in (("one.md", "no-search"), ("two.md", "withdrawn"), ("broken.md", "no-serach")):
                self.page(name, text(secret, value if policy else None, title="Ocelotine"))
            B.build(self.vault)
        files = sorted(self.index.parent.glob("bm25.json*"))
        self.assertEqual(len(files), 2)  # one rebuild also removes the superseded sidecar
        excluded = {"wiki/one.md", "wiki/two.md", "wiki/broken.md"}
        for path in files:
            with self.subTest(path=path.name):
                raw = path.read_text(encoding="utf-8").casefold()
                for word in (MARKER, "vexil", "crumhorn", "東京", "ocelotine"):
                    self.assertNotIn(word, raw)
                self.assertIn("numbat", raw)
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["policyScheme"], retrieval_policy.SCHEME)
                self.assertLessEqual(excluded, data["sourceHashes"].keys())
                self.assertLessEqual(excluded, data["sourceStats"].keys())
                for key in ("lengths", "titles", "rankingTitles"):
                    self.assertFalse(excluded & data.get(key, {}).keys())
        self.assertEqual(CLI.freshness(B.load_index(self.index), self.vault, deep=True), "current-by-hash")

    def test_search_emits_only_discoverable_pages(self):
        for value in retrieval_policy.POLICIES:
            for state in ("fresh", "stale", "blind"):
                self.fixture(state, value)
                for path in self.PATHS:
                    with self.subTest(value=value, state=state, path=path):
                        response = self.search(path)
                        found = self.paths_of(response)
                        if state == "stale" and path.startswith("filtered"):
                            # Any page changed since indexing withholds the whole filtered answer.
                            self.assertEqual(found, [])
                            self.assertIn("filterError", response)
                        elif value == "no-recall":
                            self.assertIn("wiki/secret.md", found)
                        else:
                            self.assertEqual(found, ["wiki/visible.md"])
                        if value in HIDDEN:
                            self.assertNotIn(MARKER, json.dumps(response))
                            self.assertNotIn("secret.md", json.dumps(response))

    def test_excluded_matches_do_not_consume_result_slots(self):
        for number in range(3):
            self.page(f"secret-{number}.md", text(SECRET))
        for number in range(3):
            self.page(f"visible-{number}.md", VISIBLE)
        self.build()
        for number in range(3):
            self.page(f"secret-{number}.md", text(SECRET, "no-search"))
        for state in ("stale", "blind"):
            if state == "blind":
                self.build(blind=True)
            for path in ("current", "dated", "hybrid-lexical", "hybrid-semantic", "filtered", "filtered-dated"):
                if state == "stale" and path.startswith("filtered"):
                    continue
                with self.subTest(state=state, path=path):
                    rels = [f"wiki/secret-{number}.md" for number in range(3)]
                    if path.startswith("hybrid"):
                        with self.semantic(*(rels if path == "hybrid-semantic" else ["wiki/visible-0.md"])):
                            response = CLI.search(self.vault, QUERY, 2, hybrid=True)
                    else:
                        response = self.search(path, 2)
                    self.assertEqual(len(response["results"]), 2, response)
                    self.assertTrue(all("visible" in item for item in self.paths_of(response)))

    def test_only_excluded_matches_look_like_no_match(self):
        self.fixture("blind", "no-search")
        only_hidden = self.search("current", query=MARKER)
        nothing = self.search("current", query="nonexistentword")
        for response in (only_hidden, nothing):
            response.pop("query")
        self.assertEqual(only_hidden, nothing)

    def test_dated_note_hidden_from_recall_does_not_take_the_exact_rank(self):
        self.fillers()
        self.page(f"quokka-{DATE}.md", VISIBLE)
        self.page(f"quokka-gateway-{DATE}.md", text(SECRET, "no-recall"))
        self.page("louder.md", text("quokka gateway quokka gateway quokka gateway."))
        self.build()
        found = auto_recall.recall(self.vault, DATED, 1, 1600)
        self.assertIn(f"wiki/quokka-{DATE}.md (lines", found)

    def test_removing_the_policy_restores_the_page_after_a_rebuild(self):
        for rebuild in (B.build, B.update):
            with self.subTest(rebuild=rebuild.__name__):
                self.fixture("fresh", "withdrawn")
                self.assertEqual(self.paths_of(self.search("current")), ["wiki/visible.md"])
                self.page("secret.md", text(SECRET))
                rebuild(self.vault)
                self.assertIn("wiki/secret.md", self.paths_of(self.search("current")))
                self.assertIn("wiki/secret.md", self.paths_of(self.search("dated")))

    def published(self):
        primary = json.loads(self.index.read_text(encoding="utf-8"))
        slot = primary.pop("history")["slot"]
        primary.pop("contentDigest")
        return primary, (self.index.parent / f"{self.index.name}.history-{slot}").read_bytes()

    def test_update_equals_a_full_build_across_policy_transitions(self):
        self.page("visible.md", VISIBLE)
        self.page("secret.md", text(SECRET))
        B.build(self.vault)
        for value in ("no-search", "withdrawn", "no-recall", "no-search", None):
            with self.subTest(value=value):
                self.page("secret.md", text(SECRET, value))
                with mock.patch.object(B, "build", side_effect=AssertionError("update fell back to a full build")):
                    B.update(self.vault)
                updated = self.published()
                B.build(self.vault)
                self.assertEqual(updated, self.published())
                indexed = "wiki/secret.md" in updated[0]["lengths"]
                self.assertEqual(indexed, value not in HIDDEN)

    def old_index(self):
        """An index as a version without the policy published it: every page indexed, no policyScheme."""
        self.build(blind=True)
        history = json.loads(self.published()[1])
        primary = json.loads(self.index.read_text(encoding="utf-8"))
        slot = primary.pop("history")["slot"]
        for data in (primary, history):
            data.pop("policyScheme")
        payload = B.bm25_history.encode(history)
        (self.index.parent / f"{self.index.name}.history-{slot}").write_bytes(payload)
        primary["history"] = B.bm25_history.pointer(slot, payload)
        primary.pop("contentDigest")
        primary["contentDigest"] = B._content_digest(primary)
        self.index.write_bytes(B.bm25_history.encode_primary(primary, primary["history"]))

    def test_index_without_policy_scheme_is_rebuilt_and_still_searchable(self):
        self.fillers()
        self.page("visible.md", VISIBLE)
        self.page("secret.md", text(SECRET, "no-search"))
        self.old_index()
        for path in ("current", "dated"):
            response = self.search(path)
            self.assertEqual(response["freshness"], "stale-projection")
            self.assertIn("wiki/visible.md", self.paths_of(response))
            self.assertNotIn("wiki/secret.md", self.paths_of(response))
        self.assertIsNone(auto_recall.recall(self.vault, QUERY, 5, 1600))
        self.assertIsNone(wiki_lifecycle.index_baseline(self.vault, B))
        self.assertIn(MARKER, self.index.read_text(encoding="utf-8"))
        B.update(self.vault)  # unchanged pages must not be carried over
        self.assertNotIn(MARKER, self.index.read_text(encoding="utf-8"))
        self.assertIn("wiki/visible.md (lines", auto_recall.recall(self.vault, QUERY, 5, 1600))
        self.old_index()
        script = str(ROOT / "scripts/bm25-index.py")
        self.assertEqual(wiki_lifecycle.heal_retrieval(self.vault, script, 30), "rebuilt")
        self.assertNotIn(MARKER, self.index.read_text(encoding="utf-8"))
        self.assertEqual(wiki_lifecycle.heal_retrieval(self.vault, script, 30), "current")

    def test_replacement_annotation_never_resolves_to_an_excluded_page(self):
        def replacement():
            self.build()
            results = self.search("current", query="predecessor")["results"]
            return results[0]["lifecycle"]["replacement"]

        self.page("old.md", text("predecessor", extra="status: deprecated\nsuperseded_by: nested/../middle.md\n"))
        excluded = {"declared": "nested/../middle.md", "state": "excluded"}
        for value in HIDDEN:
            with self.subTest(value=value, hop="target"):
                self.page("middle.md", text("next", value))
                self.assertEqual(replacement(), excluded)
            with self.subTest(value=value, hop="chain"):
                self.page("middle.md", text("next", extra="superseded_by: /final-secret.md\n"))
                self.page("final-secret.md", text("last", value))
                self.assertEqual(replacement(), excluded)
            with self.subTest(value=value, hop="through"):
                self.page("middle.md", text("next", value, extra="superseded_by: /final-secret.md\n"))
                self.page("final-secret.md", text("last"))
                self.assertEqual(replacement(), excluded)
        self.page("middle.md", text("next", "no-recall"))
        self.assertEqual(replacement(), {"declared": "nested/../middle.md", "target": "wiki/middle.md", "state": "resolved"})

    def recall_paths(self, secret="wiki/secret.md"):
        """Every way recall emits pages, as (name, text)."""
        yield "bm25", auto_recall.recall(self.vault, QUERY, 5, 1600)
        yield "compact", auto_recall.recall(self.vault, QUERY, 5, 1600, compact=True)
        yield "dated", auto_recall.recall(self.vault, DATED, 5, 1600)
        for name, rels in (("hybrid-semantic", (secret, "wiki/visible.md")), ("hybrid-lexical", ("wiki/visible.md",))):
            outcome = {}
            with mock.patch.object(auto_recall, "load_source", return_value=CLI), self.semantic(*rels):
                found = auto_recall.recall(self.vault, QUERY, 5, 1600, hybrid_config={"features": {}}, outcome=outcome)
            self.assertEqual(outcome["hybrid"], "used")
            yield name, found

    def test_recall_emits_only_recallable_pages(self):
        self.fillers()
        for value in retrieval_policy.POLICIES:
            self.fixture("blind", value)
            for name, found in self.recall_paths():
                with self.subTest(value=value, path=name):
                    self.assertIn("wiki/visible.md (lines", found)
                    self.assertNotIn("secret.md", found)
                    self.assertNotIn(MARKER, found)
            self.fixture("stale", value)
            for name, found in (("bm25", auto_recall.recall(self.vault, QUERY, 5, 1600)),
                                ("compact", auto_recall.recall(self.vault, QUERY, 5, 1600, compact=True))):
                with self.subTest(value=value, path=name, state="stale"):
                    self.assertNotIn("secret.md", found or "")

    def test_recall_candidate_pool_is_not_consumed_by_excluded_pages(self):
        self.fillers(300)
        for number in range(auto_recall.HYBRID_POOL + 5):
            self.page(f"secret-{number}.md", text(SECRET, "no-recall"))
        self.page("visible.md", VISIBLE)
        self.build()
        for name, found in self.recall_paths("wiki/secret-0.md"):
            with self.subTest(path=name):
                self.assertIn("wiki/visible.md (lines", found or "")
                self.assertNotIn("secret-", found)

    def test_replacement_through_a_non_recallable_page_is_not_promoted(self):
        self.fillers()
        old = text("quokka gateway old evidence.", extra="status: deprecated\nsuperseded_by: /middle.md\n")
        middle = "status: deprecated\nsuperseded_by: /final.md\n"
        final = text("fresh independent words.", extra="status: stable\n")
        for hop in (None, "middle", "final"):
            for value in retrieval_policy.POLICIES if hop else (None,):
                with self.subTest(hop=hop, value=value):
                    self.page("old.md", old)
                    self.page("middle.md", text("interim", value if hop == "middle" else None, extra=middle))
                    self.page("final.md", final if hop != "final" else text("fresh independent words.", value, extra="status: stable\n"))
                    self.build(blind=True)
                    found = auto_recall.recall(self.vault, QUERY, 5, 1600) or ""
                    if hop is None:
                        self.assertIn("wiki/final.md (lines", found)
                    else:
                        self.assertNotIn("final.md", found)
                        self.assertNotIn("middle.md", found)

    def test_page_changed_between_ranking_and_output_does_not_leak(self):
        self.page("visible.md", VISIBLE)
        secret = self.page("secret.md", text(SECRET))
        self.build()

        def withdraw():
            secret.write_text(text(SECRET, "no-search"), encoding="utf-8")

        def after(function, changes):
            def wrapped(*args, **kwargs):
                value = function(*args, **kwargs)
                if changes(args):
                    withdraw()
                return value
            return wrapped

        def ranked(args):
            return True

        def quoted(args):
            return args[0] == secret.read_text(encoding="utf-8")

        # "ranking": the page changes before it is read; "quoting": after its excerpt was taken.
        for moment, target, name, changes in (("ranking", B, "query_groups", ranked),
                                              ("quoting", B.projection, "excerpt", quoted)):
            for path in ("current", "dated", "hybrid-lexical"):
                with self.subTest(moment=moment, path=path):
                    secret.write_text(text(SECRET), encoding="utf-8")
                    with mock.patch.object(target, name, side_effect=after(getattr(target, name), changes)):
                        response = self.search(path)
                    self.assertIn("x-osb-retrieval", secret.read_text(encoding="utf-8"))
                    self.assertEqual(self.paths_of(response), ["wiki/visible.md"])
                    self.assertNotIn(MARKER, json.dumps(response))
        with self.subTest(moment="semantic evidence read before the change"):
            withdraw()
            with self.semantic("wiki/secret.md", "wiki/visible.md", sources={"wiki/secret.md": text(SECRET)}):
                response = CLI.search(self.vault, QUERY, 10, hybrid=True)
            self.assertEqual(self.paths_of(response), ["wiki/visible.md"])
            self.assertNotIn(MARKER, json.dumps(response))
        with self.subTest(moment="semantic evidence that itself declares the policy"):
            secret.write_text(text(SECRET), encoding="utf-8")
            with self.semantic("wiki/secret.md", sources={"wiki/secret.md": text(SECRET, "withdrawn")}):
                response = CLI.search(self.vault, "unmatchedword", 10, hybrid=True)
            self.assertNotIn(MARKER, json.dumps(response))


class SupersededHistoryTests(unittest.TestCase):
    def test_dated_reader_survives_removal_of_the_superseded_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory).resolve()
            (vault / "wiki").mkdir()
            (vault / "wiki/a.md").write_text("---\ntype: note\n---\n# Alpha\n", encoding="utf-8")
            (vault / "wiki/b.md").write_text("---\ntype: note\n---\n# Secretword\n", encoding="utf-8")
            index = vault / B.DEFAULT_INDEX
            B.build(vault)
            read_pointer = B.bm25_history.read_pointer
            calls = []

            def raced(fd, name):
                pointer = read_pointer(fd, name)
                calls.append(pointer)
                if len(calls) == 1:
                    (vault / "wiki/b.md").write_text("---\ntype: note\nx-osb-retrieval: withdrawn\n---\n# Secretword\n", encoding="utf-8")
                    with mock.patch.object(B.bm25_history, "read_pointer", read_pointer):
                        B.build(vault)
                return pointer

            with mock.patch.object(B.bm25_history, "read_pointer", raced):
                data = B.load_index(index, historical=True)
            self.assertEqual((len(calls), set(data["lengths"])), (2, {"wiki/a.md"}))
            self.assertEqual(len(list(index.parent.glob("bm25.json.history-*"))), 1)


if __name__ == "__main__":
    unittest.main()
