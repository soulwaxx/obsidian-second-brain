#!/usr/bin/env python3
"""Standalone CLI tests for the read-only maintenance report."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maintenance

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.root), "OBSIDIAN_AGENT_CONFIG": str(self.root / "config.json"), "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)
        self.write("a.md", "---\ntype: hub\nlast_updated: 2020-01-01\nx-osb-relationships:\n  - {type: related, target: wiki/b.md}\n---\n[[b]] [[absent]]\n# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        self.write("b.md", "---\ntype: concept\nlast_updated: 2021-01-01\n---\nbody\n")

    def write(self, name, text):
        path = self.vault / "wiki" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def cli(self, *args, vault=True):
        command = [sys.executable, "-B", str(CLI), "maintenance", "--json"]
        if vault:
            command += ["--vault", str(self.vault)]
        result = subprocess.run(command + list(args), env=self.env, text=True, capture_output=True)
        return result, json.loads(result.stdout) if result.stdout else None

    def test_findings_filters_and_pagination(self):
        result, first = self.cli("--limit", "1")
        self.assertEqual(result.returncode, 0, result.stderr or first)
        self.assertGreater(first["total"], 3)
        collected = first["findings"][:]
        current = first
        while current["continuation"]:
            cont = current["continuation"]
            result, current = self.cli("--limit", "1", "--offset", str(cont["offset"]), "--expected-snapshot", cont["expectedSnapshot"])
            self.assertEqual(result.returncode, 0, result.stderr or current)
            collected += current["findings"]
        self.assertEqual({f["type"] for f in collected}, {"consolidation", "hub", "relationship"})
        self.assertEqual(len(collected), first["total"])
        for kind in ("consolidation", "hub", "relationship"):
            _, filtered = self.cli("--type", kind, "--page", "wiki/a.md", "--severity", "warning", "--scope", "wiki")
            self.assertTrue(filtered["findings"])
            self.assertTrue(all(f["type"] == kind and f["page"] == "wiki/a.md" and f["severity"] == "warning" for f in filtered["findings"]))
        self.write("b.md", "changed\n")
        result, stale = self.cli("--offset", "1", "--expected-snapshot", first["snapshot"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale", stale["error"])
        result, _ = self.cli("--offset", "1", "--expected-snapshot", first["snapshot"], "--type", "hub")
        self.assertNotEqual(result.returncode, 0)

    def test_visibility_safety_and_config(self):
        self.write(".hidden.md", "# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        self.write("index.md", "ignored")
        outside = self.root / "outside.md"
        outside.write_text("secret")
        (self.vault / "wiki" / "outside.md").symlink_to(outside)
        (self.vault / "wiki" / "linked-dir").symlink_to(self.root, target_is_directory=True)
        (self.root / "config.json").write_text(json.dumps({"vaultPath": str(self.vault)}))
        before = {str(p.relative_to(self.vault)): p.read_bytes() for p in self.vault.rglob("*") if p.is_file() and not p.is_symlink()}
        result, output = self.cli(vault=False)
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertTrue(all(f["page"] == "wiki/a.md" for f in output["findings"]))
        after = {str(p.relative_to(self.vault)): p.read_bytes() for p in self.vault.rglob("*") if p.is_file() and not p.is_symlink()}
        self.assertEqual(before, after)
        self.assertEqual(outside.read_text(), "secret")
        (self.root / "config.json").write_text("{")
        result, _ = self.cli()
        self.assertNotEqual(result.returncode, 0)

    def test_page_and_finding_caps(self):
        with mock.patch.object(maintenance, "MAX_PAGES", 1):
            with self.assertRaisesRegex(ValueError, "page limit"):
                maintenance.scan(self.vault)
        with mock.patch.object(maintenance, "MAX_FINDINGS", 1):
            with self.assertRaisesRegex(ValueError, "findings limit"):
                maintenance.report(self.vault)

    def test_flat_thousand_pages(self):
        for number in range(998):
            self.write(f"p{number:04}.md", "---\ntype: concept\n---\nbody\n")
        result, output = self.cli("--type", "hub")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertTrue(output["findings"])

    def test_relative_markdown_does_not_fall_back(self):
        self.write("sub/h.md", "---\ntype: hub\nlast_updated: 2020-01-01\n---\n[x](./b.md) [y](../absent.md)\n")
        self.write("elsewhere/absent.md", "---\ntype: concept\n---\n")
        pages, _ = maintenance.scan(self.vault)
        self.assertEqual(pages["wiki/sub/h.md"]["links"], [])
        self.assertEqual(pages["wiki/sub/h.md"]["missing"], 2)
        self.write("sub/b.md", "---\ntype: concept\n---\n")
        self.write("absent.md", "---\ntype: concept\n---\n")
        pages, _ = maintenance.scan(self.vault)
        self.assertEqual(pages["wiki/sub/h.md"]["links"], ["wiki/absent.md", "wiki/sub/b.md"])
        self.assertEqual(pages["wiki/sub/h.md"]["missing"], 0)

    def test_index_type_invalid_unquoted_timestamp(self):
        self.write("authored.md", "---\ntype: index\nlast_updated: 2026-02-30\n---\n[[b]]\n")
        result, output = self.cli("--type", "hub", "--page", "wiki/authored.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertEqual([f["code"] for f in output["findings"]], ["hub-date-unavailable"])
        self.write("b.md", "---\ntype: concept\nlast_updated: 2026-02-30\n---\n")
        self.write("authored.md", "---\ntype: index\nlast_updated: 2020-01-01\n---\n[[b]]\n")
        _, output = self.cli("--type", "hub", "--page", "wiki/authored.md")
        self.assertEqual([f["code"] for f in output["findings"]], ["hub-date-unavailable"])

    def test_link_work_only_for_hubs(self):
        self.write("b.md", "---\ntype: concept\n---\n" + "[[x]] [y](z.md) " * 1000)
        original = maintenance.LINT._parse_links
        with mock.patch.object(maintenance.LINT, "_parse_links", wraps=original) as parse:
            maintenance.report(self.vault, kind="hub")
            self.assertEqual([call.args[0].path for call in parse.call_args_list], ["wiki/a.md"])
        with mock.patch.object(maintenance.LINT, "_parse_links", wraps=original) as parse:
            maintenance.report(self.vault, kind="relationship")
            parse.assert_not_called()

    def test_distinct_missing_suffix_lookups_are_bounded(self):
        lint = maintenance.LINT
        targets = [lint._Target(f"wiki/group{i % 20}/p{i}.md", self.vault / "x", None) for i in range(999)]
        resolver = lint._Resolver(targets, "wiki")
        with mock.patch.object(lint, "path_identity", wraps=lint.path_identity) as identity:
            for i in range(1000):
                link = lint._Link("wiki/h.md", 1, "", f"missing/p{i}", None, None, "wikilink", False)
                self.assertEqual(resolver.resolve(link), [])
            self.assertLess(identity.call_count, 8000)

    def test_suffix_ambiguity_and_identity(self):
        lint = maintenance.LINT
        paths = ["wiki/a/topic/Café.md", "wiki/b/topic/Cafe\u0301.md", "wiki/a/other.md"]
        resolver = lint._Resolver([lint._Target(p, self.vault / p, None) for p in paths], "wiki")
        link = lint._Link("wiki/h.md", 1, "", "topic/caf%C3%A9", None, None, "wikilink", False)
        self.assertEqual([item.path for item in resolver.resolve(link)], paths[:2])
        link = lint._Link("wiki/h.md", 1, "", "topic/caf%C3%A9.md", None, None, "wikilink", False)
        self.assertEqual([item.path for item in resolver.resolve(link)], paths[:2])

    def test_hub_callout_fenced_links_are_not_findings(self):
        self.write("authored.md", "---\ntype: index\nlast_updated: 2020-01-01\ntitle: '[[b]]'\n---\n"
                   "> [!example]\n> ~~~md\n> [[b]] [[absent]]\n> ~~~\n<!-- [[b]] -->\n")
        result, output = self.cli("--type", "hub", "--page", "wiki/authored.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertEqual(output["findings"], [])
        self.write("authored.md", "---\ntype: index\nlast_updated: 2020-01-01\n---\n"
                   "> [!example]\n> ~~~md\n> [[absent]]\n> ~~~\n\n[[b]]\n")
        result, output = self.cli("--type", "hub", "--page", "wiki/authored.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertEqual([f["code"] for f in output["findings"]], ["hub-potentially-stale"])

    def test_inline_comment_marker_keeps_live_link_and_updates(self):
        self.write("inline.md", "---\ntype: hub\nlast_updated: 2020-01-01\n"
                   "title: '<!--'\n---\n"
                   "Literal `<!--` followed by [[b]].\n"
                   "# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        result, output = self.cli("--page", "wiki/inline.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        codes = {f["code"] for f in output["findings"]}
        self.assertIn("hub-potentially-stale", codes)
        self.assertIn("dated-updates", codes)

    def test_unmatched_backticks_in_separate_paragraphs(self):
        self.write("inline.md", "---\ntype: hub\nlast_updated: 2020-01-01\n---\n"
                   "Unmatched ` tick.\n\n[[b]]\n\nAnother unmatched ` tick.\n")
        result, output = self.cli("--page", "wiki/inline.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        self.assertIn("hub-potentially-stale", {f["code"] for f in output["findings"]})

    def test_escaped_tick_adjacent_to_inline_comment_marker(self):
        self.write("inline.md", "---\ntype: hub\nlast_updated: 2020-01-01\n---\n"
                   "Literal \\``<!--` followed by [[b]].\n"
                   "# Update 2020-01-01\n# Update 2020-01-02\n# Update 2020-01-03\n")
        result, output = self.cli("--page", "wiki/inline.md")
        self.assertEqual(result.returncode, 0, result.stderr or output)
        codes = {f["code"] for f in output["findings"]}
        self.assertIn("hub-potentially-stale", codes)
        self.assertIn("dated-updates", codes)

    def test_escaped_labels_and_unfinished_link_work(self):
        lint = maintenance.LINT
        fm = lint._Frontmatter(False, frozenset(), (), 0)
        def page(text):
            return lint._Page("wiki/a.md", self.vault / "wiki/a.md", text, text, fm, frozenset(), frozenset(), True)
        text = r"[escaped\] label](./b.md) ![path\\name](<folder/a)b.md>) [[b]]"
        links = lint._parse_links(page(text))
        self.assertEqual({(link.syntax, link.target) for link in links},
                         {("markdown-link", "./b.md"), ("markdown-embed", "folder/a)b.md"), ("wikilink", "b")})
        self.assertEqual(lint._parse_links(page("[" + "\\" * 32)), [])
        # Maintenance refuses before parsing, while ordinary lint can still
        # parse the same valid fixture regardless of the maintenance cap.
        for text in ("[" * 30, "[x](" * 30, "[[" * 30, "[x](b.md) [y](b.md)"):
            with self.subTest(text=text):
                self.write("a.md", "---\ntype: hub\n---\n" + text)
                with mock.patch.object(maintenance, "MAX_LINK_SCAN_WORK", 20):
                    parsed = lint._parse_links(page(text))
                    if text.startswith("[x](b.md)"):
                        self.assertEqual(len(parsed), 2)
                        self.assertEqual(lint.lint_vault(self.vault)["summary"]["links_scanned"], 2)
                    with mock.patch.object(lint, "_parse_links") as parse:
                        with self.assertRaisesRegex(ValueError, "link scan work limit"):
                            maintenance.report(self.vault, kind="hub")
                        parse.assert_not_called()

    def test_overlap_work_is_linear(self):
        lint = maintenance.LINT
        counter = [0]
        class Span(tuple):
            def __getitem__(self, key):
                counter[0] += 1
                return super().__getitem__(key)
            def __iter__(self):
                counter[0] += 1
                return super().__iter__()
        class Match:
            def __init__(self, match):
                self.match = match
            def __getattr__(self, name):
                return getattr(self.match, name)
            def span(self):
                return Span(self.match.span())
        class Pattern:
            def finditer(self, text):
                return (Match(match) for match in original.finditer(text))
        original = lint._WIKILINK_RE
        count = 1000
        text = " ".join(f"[[w{i}]] [m](p{i}.md)" for i in range(count))
        fm = lint._Frontmatter(False, frozenset(), (), 0)
        page = lint._Page("wiki/a.md", self.vault / "wiki/a.md", text, text, fm, frozenset(), frozenset(), True)
        with mock.patch.object(lint, "_WIKILINK_RE", Pattern()):
            links = lint._parse_links(page)
        self.assertEqual(len(links), count * 2)
        self.assertLess(counter[0], count * 4)

    def test_missing_markdown_dependency(self):
        for json_mode in (True, False):
            command = [sys.executable, "-S", "-B", str(CLI), "maintenance", "--vault", str(self.vault)]
            if json_mode:
                command.append("--json")
            result = subprocess.run(command, env=self.env, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            message = json.loads(result.stdout)["error"] if json_mode else result.stderr
            self.assertIn("markdown-it-py", message)
            self.assertIn("pip install", message)
            self.assertNotIn("Traceback", result.stderr)
            if json_mode:
                self.assertEqual(json.loads(result.stdout)["code"], "dependency-missing")

    def test_invalid_inputs_and_limits(self):
        for args in (("--limit", "0"), ("--limit", "101"), ("--offset", "1"), ("--scope", "wiki/../x"),
                     ("--page", "wiki/index.md"), ("--expected-snapshot", "x"), ("--type", "other"), ("--severity", "error")):
            with self.subTest(args=args):
                result, _ = self.cli(*args)
                self.assertNotEqual(result.returncode, 0)
        self.write("large.md", "a" * (256 * 1024 + 1))
        result, output = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("limit", output["error"])


class GeneratedIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "OBSIDIAN_AGENT_CONFIG": str(self.root / "config.json"), "PYTHONDONTWRITEBYTECODE": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OBSIDIAN_VAULT_PATH", None)
        self.write("sub/b.md", "---\ntype: concept\nlast_updated: 2019-01-01\n---\nbody\n")

    def write(self, name, text):
        path = self.vault / "wiki" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def hub(self, body, name="start.md"):
        self.write(name, "---\ntype: hub\nlast_updated: 2020-01-01\n---\n" + body + "\n")

    def sync(self):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "skills/wiki/scripts/okf_mw/sync.py"), str(self.vault)],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def findings(self, name="start.md"):
        output = maintenance.report(self.vault, kind="hub", page="wiki/" + name)
        return [f["code"] for f in output["findings"]]

    def assertLinks(self, body, missing, name="start.md"):
        self.hub(body, name)
        page = maintenance.scan(self.vault)[0]["wiki/" + name]
        self.assertEqual((page["missing"], page["links"]), (missing, []), body)
        self.assertEqual(self.findings(name), ["hub-missing-references"] * bool(missing), body)

    def tree(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*")
                if p.is_file() and not p.is_symlink()}

    def test_generated_navigation_link_is_not_missing(self):
        self.hub("[Generated navigation](./index.md)")
        self.sync()
        before = self.tree()
        command = [sys.executable, "-B", str(CLI), "maintenance", "--json", "--vault", str(self.vault)]
        result = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["findings"], [])
        self.assertEqual(maintenance.LINT.lint_vault(self.vault)["dead_links"], [])
        self.assertEqual(self.tree(), before)

    def test_link_forms_for_root_and_nested_indexes(self):
        self.hub("x")
        self.hub("x", "sub/h.md")
        self.sync()
        for body in ("[x](index.md)", "[x](./index.md)", "[x](/wiki/index.md)", "[x](./)", "[[index]]",
                     "[[wiki/index]]", "[x](sub/index.md)", "[x](./sub/index.md)", "[x](sub/)", "[x](./sub/)",
                     "[[sub/index]]", "![[sub/index.md]]", "[x](<sub/index.md#Files>)"):
            with self.subTest(body=body):
                self.assertLinks(body, 0)
                self.assertEqual(maintenance.LINT.lint_vault(self.vault)["dead_links"], [])
        for body in ("[x](index.md)", "[x](../index.md)", "[x](../)", "[x](./)", "[x](/wiki/sub/index.md)"):
            with self.subTest(body=body):
                self.assertLinks(body, 0, "sub/h.md")

    def test_missing_index_and_broken_link_next_to_valid_one(self):
        self.hub("x")
        self.sync()
        for body in ("[x](./gone/index.md)", "[x](gone/)", "[[gone/index]]", "[x](../index.md)",
                     "[x](./index.md) [y](./absent.md)", "[[index]] [[absent]]"):
            with self.subTest(body=body):
                self.assertLinks(body, 1)

    def test_unverified_indexes_stay_missing(self):
        self.hub("x")
        self.sync()
        index = self.vault / "wiki/sub/index.md"
        generated = index.read_bytes()
        outside = self.root / "outside.md"
        outside.write_bytes(generated)

        def symlink():
            index.unlink()
            index.symlink_to(outside)

        def hardlink():
            os.link(index, self.root / "alias.md")

        def oversized():
            index.write_bytes(generated + b"x" * maintenance.MAX_FILE_BYTES)

        cases = {"hand-written": lambda: index.write_text("# Mine\n"),
                 "edited": lambda: index.write_bytes(generated + b"- mine\n"),
                 "symlink": symlink, "hardlink": hardlink, "oversized": oversized,
                 "directory": lambda: (index.unlink(), index.mkdir()),
                 "case alias": lambda: index.rename(index.with_name("Index.md"))}
        for label, mutate in cases.items():
            with self.subTest(label):
                mutate()
                self.assertLinks("[x](sub/index.md)", 1)
                if index.is_dir():
                    index.rmdir()
                for path in (index, index.with_name("Index.md"), self.root / "alias.md"):
                    path.unlink(missing_ok=True)
                index.write_bytes(generated)
                self.assertLinks("[x](sub/index.md)", 0)
        with self.subTest("symlinked directory"):
            (self.vault / "wiki/linked").symlink_to(self.vault / "wiki/sub", target_is_directory=True)
            self.assertLinks("[x](linked/index.md)", 1)
        with self.subTest("symlinked index does not fall back to the root index"):
            symlink()
            self.assertLinks("[x](index.md)", 1, "sub/h.md")

    def test_unmarked_index_is_not_verified_by_journal_or_git(self):
        self.hub("x")
        self.sync()
        index = self.vault / "wiki/sub/index.md"
        index.write_text("# Mine\n")
        journal = self.vault / ".vault-meta/okf-index-ownership.json"
        state = json.loads(journal.read_text())
        state["entries"]["wiki/sub/index.md"]["after"] = hashlib.sha256(index.read_bytes()).hexdigest()
        journal.write_text(json.dumps(state))
        self.assertLinks("[x](sub/index.md)", 1)

    def test_marker_alone_is_not_ownership(self):
        self.hub("x")
        self.sync()
        journal = self.vault / ".vault-meta/okf-index-ownership.json"
        saved = journal.read_bytes()
        for label, content in (("absent", None), ("invalid", b"{"), ("schema", b"[]"),
                               ("entry", b'{"schema":1,"entries":{"wiki/index.md":1}}')):
            with self.subTest(label):
                journal.unlink(missing_ok=True)
                if content is not None:
                    journal.write_bytes(content)
                self.assertLinks("[x](./index.md)", 1)
        outside = self.root / "journal.json"
        outside.write_bytes(saved)
        journal.unlink()
        journal.symlink_to(outside)
        self.assertLinks("[x](./index.md)", 1)

    def test_markdown_link_is_not_satisfied_by_another_index(self):
        self.write("archive/topics/c.md", "---\ntype: concept\n---\nbody\n")
        self.hub("text", "sub/hub.md")
        self.hub("text")
        self.sync()
        self.assertLinks("[Topics](topics/)", 1)
        self.assertLinks("[Topics](topics/index.md)", 1)
        self.assertLinks("[Archive](archive/topics/)", 0)
        (self.vault / "wiki/topics").symlink_to(self.vault / "wiki/archive/topics", target_is_directory=True)
        self.addCleanup((self.vault / "wiki/topics").unlink)
        self.assertLinks("[Topics](topics/)", 1)
        (self.vault / "wiki/sub/index.md").unlink()
        self.assertLinks("[Index](index.md)", 1, "sub/hub.md")
        self.assertLinks("[Root](/index.md)", 0, "sub/hub.md")
        self.assertLinks("[Root](wiki/index.md)", 0, "sub/hub.md")
        self.assertLinks("[Root](../index.md)", 0, "sub/hub.md")

    def test_rooted_and_relative_paths_name_different_indexes(self):
        self.write("topics/c.md", "---\ntype: concept\n---\nbody\n")
        self.write("sub/topics/c.md", "---\ntype: concept\n---\nbody\n")
        self.write("wiki/c.md", "---\ntype: concept\n---\nbody\n")
        self.hub("text", "sub/hub.md")
        self.hub("text")
        self.sync()
        rooted = ("[x](/index.md)", "[x](/index)", "[x](/index.md#Files)", "[x](/topics/)", "[x](/wiki/index.md)")
        for body in (*rooted, "[x](index.md)", "[x](topics/)", "[x](wiki/index.md)", "[x](../index.md)"):
            with self.subTest(body=body):
                self.assertLinks(body, 0, "sub/hub.md")
        for body in ("[x](wiki/)", "[x](wiki/index.md)", "[x](./wiki/)", "[x](/wiki/)"):
            with self.subTest(body=body):
                self.assertLinks(body, 0)
        # The rooted path must not be satisfied by the hub's own folder, nor the reverse.
        (self.vault / "wiki/topics/index.md").unlink()
        self.assertLinks("[x](/topics/)", 1, "sub/hub.md")
        self.assertLinks("[x](topics/)", 0, "sub/hub.md")
        (self.vault / "wiki/index.md").unlink()
        self.assertLinks("[x](/index.md)", 1, "sub/hub.md")
        self.assertLinks("[x](index.md)", 0, "sub/hub.md")

    def test_deeply_nested_journal_leaves_the_index_unverified(self):
        self.hub("[Generated navigation](./index.md)")
        self.sync()
        with mock.patch.object(maintenance, "_journal_entries", side_effect=RecursionError):
            self.assertEqual(self.findings(), ["hub-missing-references"])

    def test_ambiguous_index_wikilink(self):
        self.write("other/c.md", "---\ntype: concept\n---\nbody\n")
        self.hub("x")
        self.sync()
        self.assertLinks("[[index]]", 0)
        (self.vault / "wiki/index.md").unlink()
        self.assertLinks("[[index]]", 1)
        self.assertLinks("[[sub/index]]", 0)

    def test_index_is_not_freshness_evidence_or_a_page(self):
        self.hub("[x](./index.md) [[sub/index]]")
        self.sync()
        pages, hashes = maintenance.scan(self.vault)
        self.assertEqual(pages["wiki/start.md"]["links"], [])
        self.assertEqual(sorted(pages), ["wiki/start.md", "wiki/sub/b.md"])
        self.assertEqual([path for path, _ in hashes], sorted(pages))
        self.hub("[x](./index.md) [[b]]")
        self.assertEqual(maintenance.report(self.vault)["findings"], [])
        first = maintenance.report(self.vault)
        self.assertEqual(maintenance.report(self.vault, expected_snapshot=first["snapshot"]), first)
        pages, _ = maintenance.scan(self.vault, include_links=False)
        self.assertEqual((pages["wiki/start.md"]["links"], pages["wiki/start.md"]["missing"]), ([], 0))

    def test_index_changed_during_scan(self):
        self.hub("x")
        self.sync()
        self.hub("[x](./index.md)")
        index = self.vault / "wiki/index.md"
        original = maintenance.wiki_catalog.catalog
        for label, mutate in (("changed", lambda: index.write_bytes(index.read_bytes() + b"\n")),
                              ("removed", index.unlink),
                              ("added", lambda: self.write("new/index.md", "# Mine\n"))):
            with self.subTest(label):
                self.sync()
                content = index.read_bytes()

                def change(*args, **kwargs):
                    if kwargs.get("limit") == 1:  # the final checks, after links were resolved
                        patched.side_effect = original
                        mutate()
                    return original(*args, **kwargs)

                with mock.patch.object(maintenance.wiki_catalog, "catalog", side_effect=change) as patched:
                    with self.assertRaisesRegex(ValueError, "changed during maintenance scan"):
                        maintenance.scan(self.vault)
                index.write_bytes(content)

    def test_external_state_layouts(self):
        sys.path.append(str(ROOT / "skills/wiki/scripts/okf_mw"))
        import state_layout
        self.hub("x")
        for owner in ("external", "none"):
            with self.subTest(owner):
                layout = state_layout.create_external(self.vault, owner)
                self.sync()
                self.assertTrue((layout.root / "okf-index-ownership.json").is_file())
                self.assertFalse((self.vault / ".vault-meta").exists())
                before = self.tree()
                self.assertLinks("[x](./index.md)", 0)
                self.assertEqual(set(self.tree()), set(before))
                (layout.root / "okf-index-ownership.json").unlink()
                self.assertLinks("[x](./index.md)", 1)
                self.assertFalse((self.vault / ".vault-meta").exists())

    def test_git_committed_baseline_without_journal(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.vault), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            *args], check=True, capture_output=True)
        self.hub("x")
        git("init", "-q")
        self.sync()
        journal = self.vault / ".git/okf-index-ownership.json"
        self.assertLinks("[x](./index.md)", 0)
        journal.unlink()
        self.assertLinks("[x](./index.md)", 1)
        git("add", "wiki")
        git("commit", "-qm", "synthetic")
        self.assertLinks("[x](./index.md)", 0)
        self.assertFalse(journal.exists())
        self.assertFalse((self.vault / ".vault-meta").exists())
        index = self.vault / "wiki/index.md"
        index.write_bytes(index.read_bytes() + b"- mine\n")
        self.assertLinks("[x](./index.md)", 1)


if __name__ == "__main__":
    unittest.main()
