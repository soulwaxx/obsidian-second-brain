#!/usr/bin/env python3
"""Page retrieval policy on exact reads, outlines, the path catalog and generated indexes."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(1, str(MIDDLEWARE))
import lint
from module_loading import load_source
import retrieval_reads as reads
import sync
import wiki_catalog as catalog

# Frontmatter lines, then whether the page stays discoverable and readable.
CASES = {
    "plain": ("", True, True),
    "no-recall": ("x-osb-retrieval: no-recall\n", True, True),
    "no-search": ("x-osb-retrieval: no-search\n", False, True),
    "withdrawn": ("x-osb-retrieval: withdrawn\n", False, False),
    "typo": ("x-osb-retrieval: nosearch\n", False, False),
}


def page_text(name, policy=""):
    return f"---\ntype: note\ntitle: Title {name}\ndescription: Secretive {name}\n{policy}---\n# Heading {name}\nBody {name}.\n"


class PolicyCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        # Nothing here may see the user's real integration config or state root.
        self.env = {**os.environ, "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "OBSIDIAN_AGENT_CONFIG": str(self.root / "absent.json"), "OBSIDIAN_VAULT_PATH": "",
                    "PYTHONDONTWRITEBYTECODE": "1"}

    def write(self, name, text):
        target = self.vault / "wiki" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        return target

    def page(self, name, policy=""):
        return self.write(name, page_text(Path(name).stem, policy))

    def run_script(self, script, *args):
        return subprocess.run([sys.executable, str(script), *args], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=60)

    def cli(self, command, *args):
        result = self.run_script(SCRIPTS / "obsidian-second-brain.py", command, "--vault", str(self.vault), "--json", *args)
        return result.returncode, json.loads(result.stdout)

    def bridge(self, operation, params):
        result = self.run_script(SCRIPTS / "pi_wiki_tools.py", operation, json.dumps({"vault": str(self.vault), **params}))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class CatalogAndReadTests(PolicyCase):
    def setUp(self):
        super().setUp()
        self.files = {name: self.page(name + ".md", policy) for name, (policy, _, _) in CASES.items()}
        self.visible = sorted(f"wiki/{name}.md" for name, case in CASES.items() if case[1])
        self.every = sorted(f"wiki/{name}.md" for name in CASES)

    def digest(self, name):
        return reads.read_snapshot(self.vault, f"wiki/{name}.md")[1]

    def test_catalog_surfaces_leave_out_non_discoverable_pages(self):
        payload = catalog.catalog(self.vault, visible_only=True)
        self.assertEqual(payload["paths"], self.visible)
        self.assertEqual(set(payload), {"paths", "snapshot", "continuation"})  # no count of what was left out
        status, cli = self.cli("catalog")
        self.assertEqual((status, cli), (0, payload))
        self.assertEqual(self.bridge("catalog", {}), {"operation": "catalog", "ok": True, "payload": payload})

    def test_internal_inventory_keeps_every_page_and_opens_none(self):
        with patch.object(catalog, "_visible_page", side_effect=AssertionError("page opened")):
            self.assertEqual(catalog.catalog(self.vault)["paths"], self.every)

    def test_read_and_outline_per_value(self):
        for name, (_, _, readable) in CASES.items():
            with self.subTest(name=name):
                page, digest = f"wiki/{name}.md", self.digest(name)
                if readable:
                    outline = reads.outline_page(self.vault, page)
                    self.assertEqual(outline["sourceHash"], digest)
                    self.assertIn(f"Body {name}.", reads.read_page(self.vault, page, digest, section=outline["entries"][-1]["id"])["text"])
                    self.assertEqual(self.cli("outline", "--page", page)[0], 0)
                    self.assertEqual(self.cli("read", "--page", page, "--expected-hash", digest, "--start", "0", "--end", "3")[1]["text"], "---")
                    self.assertTrue(self.bridge("outline", {"page": page})["ok"])
                    self.assertTrue(self.bridge("read", {"page": page, "expectedHash": digest, "start": 0, "end": 3})["ok"])
                else:
                    self.assert_refused(name, digest)
                    self.assertEqual(reads.read_snapshot(self.vault, page)[1], digest)  # stays policy-free

    def assert_refused(self, name, digest):
        page = f"wiki/{name}.md"
        secrets = (digest, "Title " + name, "Secretive", "Body " + name, "Heading " + name)
        # A wrong hash must answer exactly like the right one, or it confirms guesses about the content.
        for expected in (digest, "0" * 64):
            calls = [
                lambda: reads.read_page(self.vault, page, expected, start=0, end=3),
                lambda: reads.read_page(self.vault, page, expected, section="metadata"),
                lambda: reads.outline_page(self.vault, page, expected_hash=expected),
            ]
            for call in calls:
                with self.assertRaises(reads.PageWithdrawn) as caught:
                    call()
                self.assert_clean(str(caught.exception), secrets)
            for command, args in (("read", ["--expected-hash", expected, "--start", "0", "--end", "3"]),
                                  ("outline", ["--expected-hash", expected])):
                status, payload = self.cli(command, "--page", page, *args)
                self.assertEqual((status, set(payload), payload["code"]), (1, {"error", "code"}, "page-withdrawn"))
                self.assert_clean(json.dumps(payload), secrets)
            for operation, params in (("read", {"expectedHash": expected, "start": 0, "end": 3}),
                                      ("outline", {"expectedHash": expected})):
                result = self.bridge(operation, {"page": page, **params})
                self.assertEqual((result["ok"], result["code"]), (False, "page-withdrawn"))
                self.assertNotIn("payload", result)
                self.assert_clean(json.dumps(result), secrets)
        with self.assertRaises(reads.PageWithdrawn):
            reads.outline_page(self.vault, page)

    def assert_clean(self, text, secrets):
        for secret in secrets:
            self.assertNotIn(secret, text)

    def test_pagination_covers_visible_pages_once(self):
        for index in range(6):
            self.page(f"z{index}.md", "" if index % 2 else "x-osb-retrieval: no-search\n")
        expected = sorted(self.visible + ["wiki/z1.md", "wiki/z3.md", "wiki/z5.md"])
        seen, continuation = [], {"offset": 0, "expectedSnapshot": None}
        while continuation:
            payload = catalog.catalog(self.vault, limit=2, offset=continuation["offset"],
                                      expected_snapshot=continuation["expectedSnapshot"], visible_only=True)
            seen += payload["paths"]
            continuation = payload["continuation"]
        self.assertEqual(seen, expected)

    def test_policy_change_between_pages_refuses_the_continuation(self):
        first = catalog.catalog(self.vault, limit=1, visible_only=True)
        continuation = first["continuation"]
        resume = lambda: catalog.catalog(self.vault, limit=1, offset=continuation["offset"],
                                         expected_snapshot=continuation["expectedSnapshot"], visible_only=True)
        # A change that keeps the page hidden leaves the visible inventory, so paging goes on.
        self.page("no-search.md", "x-osb-retrieval: withdrawn\n")
        self.assertEqual(resume()["paths"], self.visible[1:2])
        for name, policy in (("plain", "x-osb-retrieval: no-search\n"), ("withdrawn", "")):
            with self.subTest(name=name):
                original = self.files[name].read_bytes()
                self.page(name + ".md", policy)
                with self.assertRaises(catalog.CatalogChanged):
                    resume()
                self.assertEqual(self.cli("catalog", "--limit", "1", "--offset", str(continuation["offset"]),
                                          "--expected-snapshot", continuation["expectedSnapshot"])[1]["code"], "catalog-changed")
                self.assertEqual(self.bridge("catalog", {"limit": 1, **continuation})["code"], "catalog-changed")
                self.files[name].write_bytes(original)
                self.assertEqual(resume()["paths"], self.visible[1:2])

    def test_page_changed_while_its_frontmatter_is_read(self):
        original = catalog._discoverable

        def change(stream):
            result = original(stream)
            self.files["plain"].write_text(page_text("plain", "x-osb-retrieval: withdrawn\n") + "more\n")
            return result

        with patch.object(catalog, "_discoverable", side_effect=change):
            with self.assertRaises(catalog.CatalogChanged):
                catalog.catalog(self.vault, visible_only=True)
        # The descriptor itself is checked, before and after the read, not only by the later tree verification.
        parent = os.open(self.vault / "wiki", os.O_RDONLY)
        self.addCleanup(os.close, parent)
        with patch.object(catalog, "_discoverable", side_effect=AssertionError("another file was read")):
            with self.assertRaises(catalog.CatalogChanged):
                catalog._visible_page(parent, "plain.md", os.stat(self.files["no-recall"]))
        with patch.object(catalog, "_discoverable", side_effect=change):
            self.files["plain"].write_text(page_text("plain"))
            with self.assertRaises(catalog.CatalogChanged):
                catalog._visible_page(parent, "plain.md", os.stat(self.files["plain"]))

    @unittest.skipIf(os.geteuid() == 0, "permissions do not restrict root")
    def test_unopenable_page_is_left_out(self):
        self.files["plain"].chmod(0)
        self.addCleanup(self.files["plain"].chmod, 0o600)
        self.assertNotIn("wiki/plain.md", catalog.catalog(self.vault, visible_only=True)["paths"])


class FrontmatterCapTests(PolicyCase):
    def visible(self, data):
        self.write("page.md", data)
        return catalog.catalog(self.vault, visible_only=True)["paths"] == ["wiki/page.md"]

    def block(self, size, policy=""):
        """Frontmatter of exactly ``size`` bytes through the closing line."""
        head, tail = "---\ntype: note\n" + policy + "pad: ", "\n---\n"
        return head + "a" * (size - len(head) - len(tail)) + tail

    def test_cap_boundary_fails_closed(self):
        cap = catalog.MAX_FRONTMATTER_BYTES
        self.assertTrue(self.visible(self.block(cap)))
        self.assertTrue(self.visible(self.block(cap) + "body\n" * 1000))
        self.assertFalse(self.visible(self.block(cap + 1)))
        self.assertFalse(self.visible(self.block(cap + 1) + "body\n"))
        self.assertFalse(self.visible(self.block(2 * cap)))
        self.assertFalse(self.visible("---\n" + "key: value\n" * 10000))  # never closed
        self.assertFalse(self.visible("---" + " " * (cap + 10) + "\ntype: note\n---\n"))

    def test_policy_beyond_the_first_read_and_unusual_encodings(self):
        withdrawn = "x-osb-retrieval: withdrawn\n"
        self.assertFalse(self.visible("---\ntype: note\npad: " + "a" * 8000 + "\n" + withdrawn + "---\nbody\n"))
        self.assertFalse(self.visible(b"\xef\xbb\xbf" + page_text("page", withdrawn).replace("\n", "\r\n").encode()))
        self.assertFalse(self.visible(b"\xef\xbb\xbf" * 1500 + page_text("page", withdrawn).encode()))
        self.assertFalse(self.visible("---\ntype: note\n" + withdrawn + "---"))  # closing line at end of file
        self.assertFalse(self.visible("---\ntype: note\n" + withdrawn))  # unclosed but declared

    def test_ordinary_pages_stay_visible(self):
        cap = catalog.MAX_FRONTMATTER_BYTES
        for text in ("", "---", "# Title\n" + "text\n" * 40000, "x" * (2 * cap), "----\n" + "rule\n" * 40000,
                     page_text("page") + "body\n" * 40000, "---\nunclosed rule\n",
                     page_text("page") + "x-osb-retrieval: withdrawn\n"):
            with self.subTest(text=text[:20], size=len(text)):
                self.assertTrue(self.visible(text))

    def test_reading_stops_at_the_first_chunk(self):
        for text in ("# Title\n" + "text\n" * 40000, page_text("page") + "body\n" * 40000):
            stream = io.BytesIO(text.encode())
            self.assertTrue(catalog._discoverable(stream))
            self.assertEqual(stream.tell(), 4096)


class IndexTests(PolicyCase):
    def setUp(self):
        super().setUp()
        self.page("a.md")
        self.page("sub/b.md")
        self.page("sub/c.md")

    def sync(self):
        result = self.run_script(MIDDLEWARE / "sync.py", str(self.vault))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def index(self, directory=""):
        return (self.vault / "wiki" / directory / "index.md").read_text(encoding="utf-8")

    def indexes(self):
        return {str(path.relative_to(self.vault)): path.read_bytes() for path in self.vault.rglob("index.md")}

    def assert_preview_agrees(self):
        wiki = str(self.vault / "wiki")
        for path, content in self.indexes().items():
            directory = str((self.vault / path).parent)
            frontmatter = sync.root_frontmatter(content) if directory == wiki else None
            self.assertEqual(sync.build_index_content(directory, directory == wiki, None, frontmatter).encode(), content)

    def test_output_without_policies_is_unchanged(self):
        self.sync()
        self.assertEqual(self.index("sub"), "<!-- Generated by OKF middleware; do not edit. -->\n# Files\n\n"
                         "- [Title b](./b.md) - Secretive b\n- [Title c](./c.md) - Secretive c\n")
        self.assertEqual(self.index(), '---\nokf_version: "0.3"\n---\n\n<!-- Generated by OKF middleware; do not edit. -->\n'
                         "# Files\n\n- [Title a](./a.md) - Secretive a\n\n# Directories\n\n- [sub/](./sub/index.md)\n")

    def test_transitions_per_value(self):
        self.sync()
        original = self.indexes()
        for name, (policy, discoverable, _) in CASES.items():
            with self.subTest(name=name):
                self.page("sub/b.md", policy)
                self.sync()  # replacing an owned index passes the ownership check
                content = self.index("sub")
                for leak in ("./b.md", "Title b", "Secretive b"):
                    self.assertEqual(leak in content, discoverable, leak)
                self.assertIn("Title c", content)
                self.assert_preview_agrees()
                stable = self.indexes()
                self.assertNotIn("[WRITE]", self.sync())
                self.assertEqual(self.indexes(), stable)
                self.page("sub/b.md")
                self.sync()
                self.assertEqual(self.indexes(), original)

    def test_directory_of_hidden_pages_keeps_a_marker_only_index(self):
        self.write("a.md", page_text("a") + "[folder](./sub/) and [[c]]\n")
        self.sync()
        original = self.indexes()
        hidden = "x-osb-retrieval: withdrawn\n"
        self.page("sub/b.md", hidden)
        self.page("sub/c.md", "x-osb-retrieval: no-search\n")
        self.page("lonely.md", hidden)
        self.sync()
        self.assertEqual(self.index("sub"), sync.GENERATED_MARKER + "\n")
        self.assertIn("- [sub/](./sub/index.md)", self.index())
        self.assertNotIn("lonely", self.index())
        self.assert_preview_agrees()
        self.assertNotIn("[WRITE]", self.sync())
        report = lint.lint_vault(self.vault)
        self.assertEqual(report["orphans"], [])
        self.assertEqual(report["dead_links"], [])
        adopt = self.run_script(SCRIPTS / "obsidian-second-brain.py", "index-adopt", "wiki/sub/index.md",
                                "--vault", str(self.vault), "--json")
        self.assertEqual(adopt.returncode, 0, adopt.stdout + adopt.stderr)
        self.page("sub/b.md")
        self.page("sub/c.md")
        (self.vault / "wiki/lonely.md").unlink()
        self.sync()
        self.assertEqual(self.indexes(), original)

    def test_everything_hidden_at_the_root(self):
        self.sync()
        for name in ("a.md", "sub/b.md", "sub/c.md"):
            self.page(name, "x-osb-retrieval: no-search\n")
        self.sync()
        self.assertEqual(self.index(), '---\nokf_version: "0.3"\n---\n\n' + sync.GENERATED_MARKER +
                         "\n# Directories\n\n- [sub/](./sub/index.md)\n")
        (self.vault / "wiki/sub/b.md").unlink()
        (self.vault / "wiki/sub/c.md").unlink()
        self.sync()
        self.assertEqual(self.index(), '---\nokf_version: "0.3"\n---\n\n' + sync.GENERATED_MARKER + "\n")
        self.assertFalse((self.vault / "wiki/sub/index.md").exists())
        self.assert_preview_agrees()

    def test_preview_and_pinned_paths_read_line_endings_alike(self):
        for name, ending in (("sub/b.md", "\r\n"), ("sub/c.md", "\r")):
            self.write(name, page_text(Path(name).stem, "x-osb-retrieval: withdrawn\n").replace("\n", ending))
        self.sync()
        self.assert_preview_agrees()


class DiagnosticTests(PolicyCase):
    BODY = "\n# Secretheading\n\n## Emptysecret\n\n## Next\n\n[x](./deadsecret.md) and [[Ghostsecret]]\n"

    def outputs(self):
        lint_run = self.run_script(MIDDLEWARE / "lint.py", str(self.vault), "--format", "json")
        compat = self.run_script(SCRIPTS / "obsidian_compat.py", "--vault", str(self.vault), "--json")
        self.assertEqual(compat.returncode, 0, compat.stderr)
        return json.loads(lint_run.stdout), json.loads(compat.stdout)

    def test_lint_and_compat_leave_excluded_pages_out(self):
        self.write("visible.md", "---\ntype: note\n---\n\n# Visible\n\n[gone](./deadvisible.md) [hidden](/zsecret.md#none) [[zsecretbytes]]\n")
        self.write("linker.md", "---\ntype: note\n---\n\n# Linker\n\n[hidden](./zsecret.md)\n")
        self.write("other/twin.md", page_text("twin"))
        for policy, hidden in ((None, False), ("no-recall", False), ("no-search", True), ("withdrawn", True), ("typo", True)):
            line = f"x-osb-retrieval: {policy}\n" if policy else ""
            self.write("zsecret.md", f"---\ntype: note\nstatus: oddsecret\n{line}---\n{self.BODY}")
            self.write("zsecretbytes.md", f"---\ntype: note\n{line}---\n".encode() + b"\xff\xfe\n")
            self.write("zsecretdir/twin.md", f"---\ntype: note\n{line}---\n\n# Twin\n")
            for name, report in zip(("lint", "compat"), self.outputs()):
                with self.subTest(policy=policy, report=name):
                    rendered = json.dumps(report)
                    self.assertIn("deadvisible", rendered)
                    # The visible page's own link text may still be quoted; nothing else may.
                    self.assertEqual("deadsecret" in rendered, not hidden)
                    self.assertEqual("wiki/zsecret" in rendered, not hidden)
                    if name == "compat":
                        self.assertNotIn("wiki/linker.md", report["sparse_or_archive_pages"])
                    if name == "lint":
                        self.assertEqual("Emptysecret" in rendered, not hidden)
                        self.assertEqual("oddsecret" in rendered, not hidden)
                        self.assertEqual(bool(report["duplicate_basenames"]), not hidden)
                        self.assertEqual(sum(report["summary"]["category_counts"].values()),
                                         sum(len(report[key]) for key in report["summary"]["category_counts"]))

    def test_drive_advisories_count_but_do_not_name_excluded_pages(self):
        cli = load_source("policy_reads_cli", str(SCRIPTS / "obsidian-second-brain.py"))
        for name, policy in (("plain", ""), ("plain (1)", ""), ("merger", ""), ("merger (1)", "x-osb-retrieval: withdrawn\n")):
            self.page(name + ".md", policy)
        offline = {"entries": ["wiki/merger (1).md", "wiki/plain.md"], "count": 2, "truncated": False}
        with patch.dict(os.environ, self.env, clear=True):
            report = cli.sync_report({"vaultPath": str(self.vault), "sync": {"owner": "external"}}, None, self.vault, offline)
        found = {item["code"]: item for item in report["advisories"]}
        self.assertEqual(found["conflict-copies"]["entries"], ["wiki/plain (1).md"])
        self.assertIn("2 page(s)", found["conflict-copies"]["detail"])
        self.assertEqual((found["online-only-pages"]["entries"], found["online-only-pages"]["count"]), (["wiki/plain.md"], 2))
        self.assertNotIn("merger", json.dumps(report))

    def test_carriage_return_pages_are_judged_like_any_other(self):
        for ending in ("\r", "\r\n", "\n"):
            for policy, listed in (("no-recall", True), ("withdrawn", False)):
                with self.subTest(ending=repr(ending), policy=policy):
                    self.write("mac.md", f"---\ntype: concept\nx-osb-retrieval: {policy}\n---\n\nquokka zyzzyva\n".replace("\n", ending))
                    self.assertEqual("wiki/mac.md" in catalog.catalog(self.vault, visible_only=True)["paths"], listed)
                    self.assertEqual(self.run_script(SCRIPTS / "obsidian-second-brain.py", "build", "--vault", str(self.vault)).returncode, 0)
                    self.assertEqual(bool(self.cli("search", "quokka")[1]["results"]), listed)
                    self.assertEqual(self.bridge("outline", {"page": "wiki/mac.md"})["ok"], listed)


if __name__ == "__main__":
    unittest.main()
