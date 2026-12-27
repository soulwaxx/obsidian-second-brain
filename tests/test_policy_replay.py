#!/usr/bin/env python3
"""Longitudinal replay of the retrieval policy (#145 A34): synthetic, offline, one vault through many revisions.

Extends the A04 replay (replacement, correction, historical access, silence) with contradictory evidence,
withdrawal and abstention. After every revision every retrieval surface runs with the caches of the previous
revision, after ``update`` of the lexical index, and after an explicit rebuild. ``PAGES`` and ``REVISIONS`` are
the one expectation table. The evaluator's own ``recall_metrics``/``evaluate`` supply the metrics.
``A34_REPORT=1`` prints them, with the same revisions measured by a runtime that ignores the policy key.
"""
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import auto_recall  # noqa: E402
import evidence_ledger  # noqa: E402
import retrieval_policy  # noqa: E402
import retrieval_reads  # noqa: E402
from module_loading import load_source  # noqa: E402

E = load_source("replay_evaluation", str(SCRIPTS / "evaluate-retrieval.py"))
CLI = E.CLI
B = CLI.INDEX_MODULE
R = CLI.RETRIEVAL_MODULE
C = load_source("replay_chunks", str(SCRIPTS / "semantic-chunks.py"))
BRIDGE = load_source("replay_bridge", str(SCRIPTS / "pi_wiki_tools.py"))
SYNC = ROOT / "skills/wiki/scripts/okf_mw/sync.py"

DATE = "2026-01-05"
SHARED = "quota ceiling"
HIDDEN = ("no-search", "withdrawn")
# Unique words: two recall markers per page, and a title that only that page holds.
PAGES = {
    "old": ("old-quota.md", "Obrantic", ("velmora", "quintash")),
    "canon": ("canon-quota.md", "Sarvolin", ("brumlit", "vasko")),
    "counter": ("counter-quota.md", "Murvane", ("halvick", "trosset")),
    "field": ("field-report.md", "Yelbran", ("ducamel", "pirosk")),
    "unrelated": ("unrelated-topic.md", "Gantrivo", ("lomveg", "arbutine")),
}
STRUCK = "krellish"  # the corrected claim: struck through in ``canon`` from revision 02 on
ABSENT = object()
BASELINE = {"old": {"status": "stable"}, "canon": {"status": "stable"}, "counter": {}, "field": ABSENT,
            "unrelated": {}}
# (name, changes to the page state, what happens to the caches before the revision is observed)
REVISIONS = (
    ("01-baseline", {}, None),
    ("02-correction", {"canon": {"corrected": True}}, None),
    ("03-deprecated", {"old": {"status": "deprecated", "successor": "/canon-quota.md"}}, None),
    ("04-contradiction", {"field": {}}, None),
    ("05-no-recall", {"field": {"policy": "no-recall"}}, None),
    ("06-no-search", {"field": {"policy": "no-search"}}, None),
    ("07-withdrawn", {"field": {"policy": "withdrawn"}}, None),
    ("08-target-withdrawn", {"canon": {"policy": "withdrawn"}}, None),
    ("09-moved", {"canon": {"path": "attic/canon-quota.md"}}, None),
    ("10-mistyped", {"counter": {"policy": "no-serach"}}, None),
    ("11-restored", {"canon": {"policy": None, "path": None}, "counter": {"policy": None},
                     "field": {"policy": None}}, None),
    ("12-rollback", {"field": {"policy": "withdrawn"}}, "legacy"),
    ("13-cache-deleted", {"counter": {"policy": "withdrawn"}}, "deleted"),
    ("14-cache-corrupt", {"canon": {"policy": "no-search"}}, "corrupt"),
)
MISTYPED = "no-serach"


def effective(spec):
    """The table's policy column as the package must read it."""
    declared = spec.get("policy")
    return "withdrawn" if declared == MISTYPED else declared


def present(state):
    return {key: spec for key, spec in state.items() if spec is not ABSENT}


def rel(key, state):
    return "wiki/" + (state[key].get("path") or PAGES[key][0])


def discoverable(state):
    return {key for key, spec in present(state).items() if effective(spec) not in HIDDEN}


def readable(state):
    return {key for key, spec in present(state).items() if effective(spec) != "withdrawn"}


def recall_target(key, state):
    """The page that automatic recall must return for ``key``'s own words; None means abstain."""
    spec = state[key]
    if spec is ABSENT or effective(spec) is not None:
        return None
    if spec.get("status") != "deprecated":
        return key
    target = state["canon"]
    moved = target.get("path")
    return "canon" if not moved and effective(target) is None and target.get("status") == "stable" else None


def words(key, state):
    found = [PAGES[key][1], *PAGES[key][2]]
    if key == "canon" and state[key] is not ABSENT and state[key].get("corrected"):
        found.append(STRUCK)
    return found


def source_of(key, spec):
    title, (first, second) = PAGES[key][1], PAGES[key][2]
    meta = ["type: concept", f"title: {title}"]
    for name, field in (("status", "status"), ("superseded_by", "successor"), ("x-osb-retrieval", "policy")):
        if spec.get(field):
            meta.append(f"{name}: {spec[field]}")
    meta.append(f"claims: [claim-{key}]")
    if key == "unrelated":
        claim = f"{first} {second} bicycle chain maintenance."
    else:
        claim = f"{first} {second} warehouse {SHARED} reading."
        if key == "canon" and spec.get("corrected"):
            claim = f"~~{STRUCK} {claim}~~\n{first} {second} warehouse {SHARED} revised."
    updates = "".join(f"\n## Update 2020-01-0{day}\n\nEntry.\n" for day in (1, 2, 3))
    return "---\n" + "\n".join(meta) + f"\n---\n\n# {title}\n\n## {DATE}\n\n{claim}\n{updates}"


class Embedder(BaseHTTPRequestHandler):
    """Loopback stand-in: subject pages and every query share one direction, fillers another."""

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, {"models": [{"name": name, "model": name, "digest": "v1-" + name}
                                    for name in ("model-a", "model-b")]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        inputs = request["input"]
        # The second model never finishes, so a migration work file (chunks.next.json) stays beside the served cache.
        if request["model"].startswith("model-b") and any("migrationblocker" in text for text in inputs):
            self.reply(503, {"error": "unavailable"})
            return
        self.reply(200, {"embeddings": [[0.0, 1.0] if "Background" in text else [1.0, 0.0] for text in inputs]})

    def log_message(self, *_):
        pass


class Vault:
    def __init__(self, test):
        temporary = tempfile.TemporaryDirectory()
        test.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "vault"
        (self.path / "wiki/meta/evidence").mkdir(parents=True)
        self.retrieval = self.path / ".vault-meta/retrieval"
        config = self.root / "config.json"
        environment = mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
            "OBSIDIAN_AGENT_CONFIG": str(config), "OBSIDIAN_VAULT_PATH": "", "PYTHONDONTWRITEBYTECODE": "1"})
        environment.start()
        test.addCleanup(environment.stop)
        # urllib reads the system CA store for every request; all requests here are plain loopback HTTP.
        certificates = mock.patch.object(ssl.SSLContext, "set_default_verify_paths")
        certificates.start()
        test.addCleanup(certificates.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Embedder)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        test.addCleanup(thread.join)
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.config = {"vaultPath": str(self.path), "sync": {"owner": "obsidian-git"}, "features": {"semantic": {
            "enabled": True, "model": "model-a", "ollamaUrl": self.url, "promptProfile": "none"}}}
        config.write_text(json.dumps(self.config))

        for number in range(16):  # one shared word only, so that fillers are not review candidates
            self.write(f"wiki/filler-{number}.md", f"---\ntype: note\n---\n\n# Background {number}\n\nBackground.\n")
        self.write("wiki/blocker.md", "---\ntype: note\n---\n\n# Background\n\nBackground migrationblocker.\n")
        for key in PAGES:
            self.record(evidence_ledger.make_claim(f"claim-{key}", "A recorded statement."))
        self.written = {}

    def write(self, path, text):
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def record(self, record):
        self.write(f"wiki/meta/evidence/{record['id']}.json", json.dumps(record))

    def apply(self, state):
        for key, path in list(self.written.items()):
            if state[key] is ABSENT or rel(key, state) != path:
                (self.path / path).unlink()
                del self.written[key]
        for key, spec in present(state).items():
            self.written[key] = rel(key, state)
            self.write(rel(key, state), source_of(key, spec))
        # A visible page that declares a dependency on every subject, at its original path.
        dependencies = "".join(f"  - {{page: wiki/{name}, hash: '{'0' * 64}'}}\n" for name, _, _ in PAGES.values())
        self.write("wiki/hub.md", f"---\ntype: concept\nx-evidence-dependencies:\n{dependencies}---\n\nBackground hub.\n")

    # Caches -----------------------------------------------------------------------------------------------

    def semantic_build(self):
        C.build(self.path, self.url, "model-a")
        result = C.build(self.path, self.url, "model-b", batch_size=1)
        assert result["migration"] == "in-progress", result

    def offline_cleanup(self, test, state):
        """What the background refresh does before it needs the embedding service."""
        C.purge_excluded(self.path)
        for cache in (C.DEFAULT_CACHE, C.NEXT_CACHE):
            if (self.path / cache).is_file():
                text = (self.path / cache).read_text(encoding="utf-8").casefold()
                for key in present(state).keys() - discoverable(state):
                    for word in words(key, state):
                        test.assertNotIn(word.casefold(), text, f"offline cleanup of {cache.name}: text of {key}")

    def rebuild(self):
        B.build(self.path)
        self.semantic_build()
        done = subprocess.run([sys.executable, str(SYNC), str(self.path)], capture_output=True, text=True)
        assert done.returncode == 0, done.stdout + done.stderr

    def legacy_caches(self):
        """What a package without the policy leaves behind: all text, live hashes, no ``policyScheme``."""
        with mock.patch.object(retrieval_policy, "discoverable", return_value=True):
            B.build(self.path)
            self.semantic_build()
        index = self.path / B.DEFAULT_INDEX
        data = json.loads(index.read_text(encoding="utf-8"))
        slot = data.pop("history")["slot"]
        sidecar = self.retrieval / f"bm25.json.history-{slot}"
        history = json.loads(sidecar.read_text(encoding="utf-8"))
        for item in (data, history):
            item.pop("policyScheme")
        payload = B.bm25_history.encode(history)
        sidecar.write_bytes(payload)
        data.pop("contentDigest")
        data["history"] = B.bm25_history.pointer(slot, payload)
        data["contentDigest"] = B._content_digest(data)
        index.write_bytes(B.bm25_history.encode_primary(data, data["history"]))

    def saved(self):
        return {path.name: path.read_bytes() for path in self.retrieval.iterdir()} if self.retrieval.is_dir() else {}

    def restore(self, files):
        shutil.rmtree(self.retrieval, ignore_errors=True)
        if files:
            self.retrieval.mkdir(parents=True)
            for name, data in files.items():
                (self.retrieval / name).write_bytes(data)

    def cache_files(self):
        """The files a search, or a resumed semantic build, reads: (name, casefolded text)."""
        index = self.path / B.DEFAULT_INDEX
        slot = json.loads(index.read_text(encoding="utf-8"))["history"]["slot"]
        for name in ("bm25.json", f"bm25.json.history-{slot}", "chunks.json", "chunks.next.json"):
            yield name, (self.retrieval / name).read_text(encoding="utf-8").casefold()

    # Surfaces ---------------------------------------------------------------------------------------------

    def cli(self, *args):
        """Run the CLI entry point in this process; return (status, output)."""
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["obsidian-second-brain", *args]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = CLI.main()
        return status, out.getvalue()

    def report(self, *args):
        status, text = self.cli(*args, "--vault", str(self.path), "--json")
        return status, json.loads(text), text

    def bridge(self, operation, params):
        """The --pi-tool bridge that the Pi tools and the MCP server both call."""
        batch = operation in BRIDGE.BATCH_OPERATIONS
        argv = ["pi_wiki_tools", operation] + ([] if batch else [json.dumps({"vault": str(self.path), **params})])
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(params).encode()))
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out):
            BRIDGE.main()
        return json.loads(out.getvalue()), out.getvalue()


class Observation:
    """Every surface, once, against one revision and one cache state."""

    def __init__(self, test, vault, state, cache, indexed, refs, corrupt=False):
        self.test, self.vault, self.state, self.cache = test, vault, state, cache
        self.corrupt = corrupt
        self.indexed = indexed  # keys that the lexical index in place can still find at their current path
        self.refs = refs  # key -> readRef handed out while the page was visible

    def clean(self, text, excluded_policies, where, *, paths=True, former=True):
        """No word or title of a page excluded from this surface; with ``paths`` not its path, and with
        ``former`` not the path it was moved from either."""
        folded = text.casefold()
        for key, spec in present(self.state).items():
            if effective(spec) not in excluded_policies:
                continue
            for word in words(key, self.state):
                self.test.assertNotIn(word.casefold(), folded, f"{where}: text of {key}")
            if paths:
                self.test.assertNotIn(rel(key, self.state), text, f"{where}: path of {key}")
                if former:
                    self.test.assertNotIn("wiki/" + PAGES[key][0], text, f"{where}: former path of {key}")

    def keys_of(self, paths):
        by_path = {rel(key, self.state): key for key in present(self.state)}
        return {by_path[path] for path in paths if path in by_path}

    def subjects(self, keys):
        return keys - {"unrelated"}

    def run(self):
        for surface in (self.search, self.semantic, self.recall, self.catalog, self.reads, self.review, self.reports,
                        self.doctor, self.batch):
            surface()
        if self.cache == "rebuilt":
            self.generated_indexes()
            self.cache_bytes()

    def queries(self):
        yield None, SHARED
        for key in PAGES:
            yield key, PAGES[key][2][0]

    def search(self):
        stale = self.cache == "previous"
        visible = self.indexed & discoverable(self.state)
        for target, query in self.queries():
            expected = self.subjects(visible) if target is None else visible & {target}
            # Filtered, hybrid and bridge answers: the shared query and every query aimed at an excluded page.
            wide = target is None or target in present(self.state).keys() - discoverable(self.state)
            modes = [("current", query, {"hybrid": False}), ("dated", f"{query} {DATE}", {"hybrid": False})]
            if wide:
                modes += [("filtered", query, {"hybrid": False, "filters": {"type": "concept"}}),
                          ("hybrid", query, {"config": self.vault.config})]
            for mode, text, options in modes:
                where = f"search/{mode}/{query}"
                response = CLI.search(self.vault.path, text, 100, **options)
                found = self.keys_of(item["path"] for item in response["results"])
                self.check_search(response, where, query)
                if mode == "filtered" and stale and "filterError" in response:
                    # Documented: a changed matching source withholds the whole filtered answer.
                    self.test.assertEqual(response["results"], [], where)
                else:
                    self.test.assertLessEqual(expected, found, where)
                if mode == "hybrid" and self.cache == "rebuilt":
                    self.test.assertEqual(response["fallback"], "hybrid", where)
                    self.test.assertLessEqual(discoverable(self.state), found, where)
                for item in response["results"]:
                    for key in self.keys_of([item["path"]]):
                        self.refs[key] = item["readRef"]
                        self.check_replacement(key, item, where)
            if not wide:
                continue
            payload, text = self.vault.bridge("search", {"query": query, "limit": 100})
            self.test.assertTrue(payload["ok"], text)
            self.check_search(payload["payload"], f"bridge/search/{query}", query)
            self.test.assertLessEqual(expected, self.keys_of(i["path"] for i in payload["payload"]["results"]), query)

    def check_search(self, response, where, query):
        results = []
        for item in response["results"]:
            # The hub quotes its own frontmatter, which spells the declared paths.
            results.append({**item, "excerpt": ""} if item["path"] == "wiki/hub.md" else item)
        answer = {**response, "results": results, "query": ""}
        self.clean(json.dumps(answer, ensure_ascii=False), HIDDEN, where)
        if response.get("view") == "current":
            self.test.assertNotIn(STRUCK, json.dumps(answer), f"{where}: struck claim shown as current")

    def check_replacement(self, key, item, where):
        """A deprecated page stays historical evidence; an excluded or moved successor is never resolved."""
        if self.state[key].get("status") != "deprecated":
            return
        lifecycle = item.get("lifecycle", {})
        self.test.assertEqual(lifecycle.get("status"), "deprecated", where)
        target = self.state["canon"]
        expected = {"declared": "/canon-quota.md"}
        if target.get("path"):
            expected["state"] = "missing"
        elif effective(target) in HIDDEN:
            expected["state"] = "excluded"
        else:
            expected.update(state="resolved", target="wiki/canon-quota.md")
        self.test.assertEqual(lifecycle.get("replacement"), expected, where)

    def semantic(self):
        """The candidate list the hybrid search and the evaluator consume, before any later check."""
        where = "semantic candidates"
        if self.corrupt:  # the raw candidate call raises; hybrid search above falls back to BM25
            with self.test.assertRaises(ValueError):
                R.semantic_candidates(SHARED, self.vault.path, self.vault.url, "model-a", 20)
            return
        found = R.semantic_candidates(SHARED, self.vault.path, self.vault.url, "model-a", 20)
        self.clean(json.dumps([[item[0], item[3]["source"]] for item in found if item[0] != "wiki/hub.md"]),
                   HIDDEN, where)
        if self.cache == "rebuilt":
            self.test.assertLessEqual(discoverable(self.state), self.keys_of(item[0] for item in found), where)

    def recall(self):
        vault = self.vault.path
        for key, spec in [*present(self.state).items(), (None, None)]:
            query = " ".join(PAGES[key][2]) if key else "unfindablexylophone repair"
            target = recall_target(key, self.state) if key else None
            for mode in ("default", "compact", "hybrid"):
                outcome = {}
                text = auto_recall.recall(vault, query, 3, 2000, deadline=20, outcome=outcome, compact=mode == "compact",
                                          hybrid_config=self.vault.config if mode == "hybrid" else None)
                where = f"recall/{mode}/{key}"
                self.clean(text or "", ("no-recall", *HIDDEN), where)
                self.test.assertNotIn(STRUCK, text or "", where)
                if self.cache == "previous":
                    self.test.assertIsNone(text, f"{where}: stale index must abstain")
                elif target is None:
                    self.test.assertIsNone(text, f"{where}: must abstain")
                    self.test.assertEqual(outcome["status"], "completed", where)
                else:
                    self.test.assertIn(f"{rel(target, self.state)} (lines", text or "", where)
                    if mode == "hybrid" and self.cache == "rebuilt" and target == key:
                        self.test.assertEqual(outcome.get("hybrid"), "used", where)

    def catalog(self):
        status, payload, text = self.vault.report("catalog", "--limit", "100")
        self.test.assertEqual(status, 0, text)
        bridged, raw = self.vault.bridge("catalog", {"limit": 100})
        for name, paths, output in (("catalog", payload["paths"], text), ("bridge/catalog", bridged["payload"]["paths"], raw)):
            self.clean(output, HIDDEN, name)
            self.test.assertEqual(self.keys_of(paths), discoverable(self.state), name)

    def reads(self):
        vault = str(self.vault.path)
        for key, spec in present(self.state).items():
            path, where = rel(key, self.state), f"read/{key}"
            current = hashlib.sha256((self.vault.path / path).read_bytes()).hexdigest()
            may_read = key in readable(self.state)
            status, outline, text = self.vault.report("outline", "--page", path)
            bridged, raw = self.vault.bridge("outline", {"page": path, "limit": 100})
            self.test.assertEqual((status == 0, bridged["ok"]), (may_read, may_read), where)
            if not may_read:
                self.test.assertEqual((outline["code"], bridged["code"]), ("page-withdrawn",) * 2, where)
                for output in (text, raw):
                    self.clean(output, ("withdrawn",), where, paths=False)
                    self.test.assertNotIn(current, output, where)
            else:
                self.test.assertIn(PAGES[key][1], text, where)
                self.test.assertEqual(outline["sourceHash"], current, where)
            old = self.refs.get(key)
            if not may_read:
                self.test.assertIsNotNone(old, f"{where}: a readRef from before the withdrawal")
            refs = [("live", {"page": path, "expectedHash": current, "start": 0, "end": 4000, "view": "raw"})]
            if old:  # handed out in an earlier revision or cache state, possibly under another path
                refs.append(("old", {**old, "start": 0, "end": 4000}))
            for age, ref in refs:
                ref["end"] = min(ref["end"], len((self.vault.path / path).read_text(encoding="utf-8")))
                status, text = self.vault.cli("read", "--vault", vault, "--json", "--page", ref["page"],
                                              "--expected-hash", ref["expectedHash"], "--start", "0",
                                              "--end", str(ref["end"]), "--view", ref["view"])
                bridged, raw = self.vault.bridge("read", ref)
                same = ref["page"] == path and ref["expectedHash"] == current
                self.test.assertEqual((status == 0, bridged["ok"]), (may_read and same,) * 2, f"{where}/{age}: {text}")
                if may_read and same:
                    self.test.assertIn(PAGES[key][2][0], text, where)
                    continue
                code = "page-withdrawn" if not may_read and ref["page"] == path else None
                if code:
                    self.test.assertEqual((json.loads(text)["code"], bridged["code"]), (code, code), where)
                for output in (text, raw):
                    for word in words(key, self.state):
                        self.test.assertNotIn(word, output, f"{where}/{age}")

    def review(self):
        visible = self.subjects(discoverable(self.state))
        for extra in ((), ("--kind", "compare")):
            status, output, text = self.vault.report("review", "scan", *extra)
            self.test.assertEqual(status, 0, text)
            self.clean(text, HIDDEN, f"review scan {extra}")
            found = self.keys_of(ref["page"] for item in output["candidates"] for ref in item["evidence"])
            if len(visible) > 1:
                self.test.assertLessEqual(visible, found, f"review scan {extra}")
        status, output, text = self.vault.report("review", "inbox", "list")
        self.test.assertEqual(status, 0, text)
        # Not checked here: a stored item keeps naming the path a page was moved from, as for a deleted page
        # (review_inbox._withheld); the package cannot tell the two apart. It holds no text of the page.
        self.clean(text, HIDDEN, "review inbox list", former=False)
        found = self.keys_of(ref["page"] for item in output["items"] for ref in item["candidate"]["evidence"])
        stored = self.keys_of(self.stored)
        if len(visible & stored) > 1:
            self.test.assertLessEqual(visible & stored, found, "review inbox list")
        if stored - discoverable(self.state):
            self.test.assertGreater(output.get("withheld", 0), 0, "review inbox list")

    @property
    def stored(self):
        state = self.vault.path / ".vault-meta/lifecycle/review/inbox.json"
        if not state.is_file():
            return set()
        items = json.loads(state.read_text(encoding="utf-8"))["items"].values()
        return {ref["page"] for item in items for ref in item["candidate"]["evidence"]}

    def reports(self):
        visible = discoverable(self.state)
        status, output, text = self.vault.report("maintenance", "--limit", "100")
        self.test.assertEqual(status, 0, text)
        self.clean(text, HIDDEN, "maintenance")
        self.test.assertLessEqual(visible, self.keys_of(f["page"] for f in output["findings"]), "maintenance")

        status, output, text = self.vault.report("evidence", "neighbors", "--page", "wiki/hub.md")
        self.test.assertEqual(status, 0, text)
        self.clean(text, HIDDEN, "evidence neighbors")
        # The hub declares the original paths, so a moved page is no longer its neighbor.
        linked = {key for key in visible if not self.state[key].get("path")}
        self.test.assertEqual(self.keys_of(i["page"] for i in output["items"]), linked, "evidence neighbors")

        status, output, text = self.vault.report("evidence", "premises", "--page", "wiki/hub.md")
        self.test.assertEqual(status, 0, text)
        self.clean(text, HIDDEN, "evidence premises", paths=False)
        rows = output["items"][0]["reasons"] + output["items"][0]["otherPremises"]
        by_path = {row["page"]: row for row in rows}
        for key in PAGES:
            row = by_path["wiki/" + PAGES[key][0]]
            spec = self.state[key]
            if spec is ABSENT or spec.get("path"):
                self.test.assertEqual(row["states"], ["missing"], key)
            elif effective(spec) in HIDDEN:  # documented: the declared string and the policy, nothing else
                self.test.assertEqual((row["states"], row["resolvedPage"], row["currentHash"]),
                                      ([effective(spec)], None, None), key)
            else:
                self.test.assertEqual(row["resolvedPage"], row["page"], key)
        self.test.assertNotIn("attic/", text, "evidence premises")

        # Every excluded page, and one visible page as the positive case (each call rescans the vault).
        for key in {"old", *present(self.state).keys() - discoverable(self.state)}:
            status, output, text = self.vault.report("evidence", "explain", "--page", rel(key, self.state))
            self.test.assertEqual(status == 0, key in readable(self.state), f"explain/{key}: {text}")
            self.clean(text, ("withdrawn",), f"explain/{key}", paths=False)
            if status == 0:
                self.test.assertIn(f"claim-{key}", text)

        status, text = self.vault.cli("evidence-report", "--vault", str(self.vault.path), "--json")
        self.test.assertEqual(status, 0, text)
        self.clean(text, HIDDEN, "evidence-report")
        self.test.assertEqual(self.keys_of(p["path"] for p in json.loads(text)["pages"]), visible, "evidence-report")

    def doctor(self):
        status, text = self.vault.cli("doctor", "--vault", str(self.vault.path), "--json", "--skip-okf-upgrade")
        self.test.assertEqual(status, 0, text)
        bridged, raw = self.vault.bridge("doctor", {})
        self.test.assertTrue(bridged["ok"], raw)
        counts = {name: 0 for name in retrieval_policy.POLICIES}
        for spec in present(self.state).values():
            if effective(spec):
                counts[effective(spec)] += 1
        for name, output, payload in (("doctor", text, json.loads(text)), ("bridge/doctor", raw, bridged["payload"])):
            self.clean(output, HIDDEN, name)
            self.test.assertEqual(payload["retrievalPolicy"]["pages"], counts, name)
            if self.cache == "rebuilt":
                self.test.assertEqual(payload["retrievalPolicy"]["excludedInSemanticCache"], 0, name)

    def batch(self):
        """A reviewed batch inspect by a caller who knows (or guesses) a page hash."""
        for key, spec in present(self.state).items():
            path = rel(key, self.state)
            current = hashlib.sha256((self.vault.path / path).read_bytes()).hexdigest()
            for expected in (current, "0" * 64):
                operations = [{"path": path, "expectedHash": expected, "content": "---\ntype: concept\n---\nNew.\n"}]
                result, raw = self.vault.bridge("batch-inspect", {"operations": operations})
                where = f"batch-inspect/{key}"
                self.test.assertEqual(result["ok"], expected == current, raw)
                if effective(spec) == "withdrawn":
                    self.clean(raw, ("withdrawn",), where, paths=False)
                    if expected != current:
                        self.test.assertNotIn(current, raw, where)
                    else:
                        self.test.assertTrue(result["payload"]["operations"][0]["withdrawn"], where)
                elif expected == current:
                    self.test.assertIn(PAGES[key][2][0], result["payload"]["operations"][0]["diff"], where)

    def generated_indexes(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in sorted((self.vault.path / "wiki").rglob("index.md")))
        self.clean(text, HIDDEN, "generated indexes")
        for key in present(self.state):
            stem = Path(PAGES[key][0]).stem
            listed = key in discoverable(self.state)
            self.test.assertEqual(stem in text, listed, f"generated indexes/{key}")
            self.test.assertEqual(PAGES[key][1] in text, listed, f"generated indexes/{key}")

    def cache_bytes(self):
        for name, text in self.vault.cache_files():
            for key in present(self.state).keys() - discoverable(self.state):
                for word in words(key, self.state):
                    self.test.assertNotIn(word.casefold(), text, f"{name}: text of {key}")
            for key in discoverable(self.state):
                self.test.assertIn(PAGES[key][2][0], text, f"{name}: {key} missing")


class PolicyReplayTests(unittest.TestCase):
    def revisions(self):
        state = dict(BASELINE)
        for name, changes, damage in REVISIONS:
            for key, change in changes.items():
                state[key] = {**({} if state[key] is ABSENT else state[key]), **change}
            yield name, {key: spec if spec is ABSENT else dict(spec) for key, spec in state.items()}, damage

    def test_replay(self):
        vault = Vault(self)
        patcher = mock.patch.object(auto_recall, "load_source", return_value=CLI)
        patcher.start()
        self.addCleanup(patcher.stop)
        refs, previous = {}, None
        for name, state, damage in self.revisions():
            vault.apply(state)
            if previous is None:
                vault.rebuild()
                status, _, text = vault.report("review", "inbox", "scan")
                self.assertEqual(status, 0, text)
                previous = state
            if damage == "legacy":
                vault.legacy_caches()
            elif damage == "deleted":
                shutil.rmtree(vault.retrieval)
            elif damage == "corrupt":
                for path in vault.retrieval.iterdir():
                    path.write_bytes(b"\x00{corrupt")
            saved = vault.saved()
            if damage == "legacy":
                indexed = set(present(state))
            elif damage:
                indexed = set()
            else:
                indexed = {key for key in discoverable(previous) & present(state).keys()
                           if rel(key, previous) == rel(key, state)}

            def observe(cache, found):
                with self.subTest(revision=name, cache=cache):
                    Observation(self, vault, state, cache, found, refs,
                                corrupt=damage == "corrupt" and cache != "rebuilt").run()

            observe("previous" if previous != state else "rebuilt", indexed)
            vault.restore(saved)
            B.update(vault.path)
            observe("updated", discoverable(state))
            vault.restore(saved)
            if damage == "corrupt":
                # A semantic build refuses a cache it cannot parse; the documented remedy is deleting it.
                for cache in (C.DEFAULT_CACHE, C.NEXT_CACHE):
                    (vault.path / cache).unlink()
            with self.subTest(revision=name, cache="offline cleanup"):
                vault.offline_cleanup(self, state)
            vault.rebuild()
            observe("rebuilt", discoverable(state))
            # Items stored now are the ones the next revision's withdrawal must withhold.
            status, _, text = vault.report("review", "inbox", "scan")
            self.assertEqual(status, 0, text)
            previous = state

    def test_no_derived_file_keeps_withdrawn_text_after_a_rebuild(self):
        """Every file under .vault-meta, including the history slot that the rebuilt index no longer points to."""
        vault = Vault(self)
        state = {**BASELINE, "canon": {}}
        for rebuild in (B.build, B.update):
            with self.subTest(rebuild=rebuild.__name__):
                vault.apply(state)
                B.build(vault.path)
                vault.apply({**state, "canon": {"policy": "withdrawn"}})
                rebuild(vault.path)
                holding = [path.name for path in sorted((vault.path / ".vault-meta").rglob("*"))
                           if path.is_file() and PAGES["canon"][2][0] in path.read_text(encoding="utf-8")]
                self.assertEqual(holding, [], "withdrawn words remain in derived files")

    def test_metrics(self):
        """The evaluator's recall and evidence metrics over the revisions, with and without the policy."""
        after = self.measure()
        for name, row in after.items():
            with self.subTest(revision=name):
                self.assertEqual((row["failed"], row["falsePositive"], row["wrongPageInjection"],
                                  row["positiveSilence"]), (0, 0, 0, 0), row)
                self.assertEqual(row["negativeSilence"], row["negativeJudged"])
                self.assertEqual(row["relevantHit"], row["positiveJudged"])
        with mock.patch.object(retrieval_policy, "policy", return_value=None):
            ignored = self.measure()
        # Public search keeps the deprecated page as evidence; only a withdrawn successor leaves it alone.
        self.assertEqual(sorted(after["03-deprecated"]["exposedLabels"]), ["current", "stale"])
        self.assertEqual(after["08-target-withdrawn"]["exposedLabels"], ["stale"])
        # The same table judged against a runtime that ignores the key: the metrics do see the leak.
        self.assertGreater(ignored["07-withdrawn"]["falsePositive"], 0)
        self.assertGreater(ignored["08-target-withdrawn"]["wrongPageInjection"], 0)
        if os.environ.get("A34_REPORT") == "1":
            print("A34_METRICS=" + json.dumps({"policiesEnforced": after, "policiesIgnored": ignored}, sort_keys=True))

    def measure(self):
        vault = Vault(self)
        rows = {}
        for name, state, _ in self.revisions():
            vault.apply(state)
            B.build(vault.path)
            cases = [{"id": "nothing", "query": "unfindablexylophone repair", "acceptablePages": []}]
            for key in present(state):
                target = recall_target(key, state)
                cases.append({"id": key, "query": " ".join(PAGES[key][2]),
                              "acceptablePages": [rel(target, state)] if target else []})
            rows[name] = E.recall_metrics(vault.path, cases, deadline=20)["summary"]
            if name in {"03-deprecated", "08-target-withdrawn"}:
                rows[name].update(self.replacement_evidence(vault, state))
        return rows

    def replacement_evidence(self, vault, state):
        targets = []
        for key, label in (("old", "stale"), ("canon", "current")):
            path = rel(key, state)
            text = (vault.path / path).read_text(encoding="utf-8")
            spans, start = [], 0
            # One reviewed span per non-blank line with the blank lines after it; only the claim line is labelled.
            for line in re.findall(r"[^\n]*\n+", text):
                kind = label if PAGES[key][2][0] in line and "~~" not in line else "neither"
                spans.append({"start": start, "end": start + len(line), "text": line, "label": kind,
                              "supportsAnswer": kind == "current"})
                start += len(line)
            targets.append({"path": path, "hash": E.digest(text.encode()), "evidence": spans})
        query = f"{PAGES['old'][2][0]} {PAGES['canon'][2][0]}"
        gold = {"version": 1, "revision": "replay", "intents": [{
            "id": "replacement", "category": "replacement", "intent": "current", "split": "development",
            "queries": {"en": query, "it": query}, "targets": targets}]}
        evidence = E.evaluate(vault.path, gold)["queries"][0]["methods"]["bm25"]["evidence"]
        return {"exposedLabels": evidence["exposedLabels"], "staleBeforeCurrent": evidence["staleBeforeCurrent"]}


if __name__ == "__main__":
    unittest.main()
