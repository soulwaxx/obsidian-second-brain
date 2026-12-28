"""Previewed selected export over temporary vaults.

``--measure`` instead times preview and apply on a synthetic 1,000-page vault (not part of the tests).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import maintenance
import wiki_export

CLI = ROOT / "scripts/obsidian-second-brain.py"
SECRET = "ghp_" + "a1B2" * 10
NOT_UTF8 = b"---\ntype: Note\n---\n\xff\xfe\n"


def page(body="Text.", **meta):
    # JSON values are YAML flow values.
    front = "".join(f"{key.replace('__', '-')}: {json.dumps(value)}\n" for key, value in {"type": "Note", **meta}.items())
    return f"---\n{front}---\n{body}\n".encode("utf-8")


def tree(root):
    """Every entry under ``root`` with its content, mode and modification time."""
    result = {}
    for folder, folders, names in os.walk(root):
        for name in folders + names:
            path = Path(folder, name)
            info = path.lstat()
            data = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
            result[str(path.relative_to(root))] = (data, info.st_mode, info.st_mtime_ns)
    return result


def case_insensitive(folder):
    probe = Path(folder, "CaseProbe")
    probe.write_bytes(b"")
    try:
        return Path(folder, "caseprobe").exists()
    finally:
        probe.unlink()


class Vault(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.out = self.root / "out"
        self.output = self.out / "export"
        self.out.mkdir()

    def write(self, name, content=None, **meta):
        path = self.vault / "wiki" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(page(**meta) if content is None else content)
        return path

    def build(self, *names, prefixes=(), output=None):
        return wiki_export.build(self.vault, output or self.output, [f"wiki/{name}.md" for name in names],
                                 [f"wiki/{prefix}" if prefix else "wiki" for prefix in prefixes])

    def apply(self, *names, prefixes=(), confirm=None, output=None):
        output = output or self.output
        if confirm is None:
            confirm = self.build(*names, prefixes=prefixes, output=output)["planHash"]
        return wiki_export.apply(self.vault, output, [f"wiki/{name}.md" for name in names],
                                 [f"wiki/{prefix}" if prefix else "wiki" for prefix in prefixes], confirm)

    def refuses(self, pattern, call, *args, **kwargs):
        with self.assertRaisesRegex(ValueError, pattern) as caught:
            call(*args, **kwargs)
        return str(caught.exception)

    def assert_nothing_published(self, *left):
        self.assertEqual(sorted(os.listdir(self.out)), sorted(left))

    @staticmethod
    def names(plan):
        return [item["page"][5:-3] for item in plan["pages"]]

    @staticmethod
    def warned(plan, code=None):
        """(code, target, reason, resolved) of the dependency warnings."""
        return sorted((item["code"], item["target"], item.get("reason"), item.get("resolved"))
                      for item in plan["warnings"] if "target" in item and code in (None, item["code"]))


class ExportTest(Vault):
    def test_preview_writes_nothing(self):
        self.write("a", body="[[b]]")
        self.write("b")
        before = tree(self.root)
        plan = self.build("a")
        self.assertEqual(tree(self.root), before)
        self.assertEqual(self.names(plan), ["a"])
        self.assertIn("not updated or withdrawn later", plan["notices"][0])

    def test_exact_bytes_modes_manifest_and_untouched_vault(self):
        contents = {
            "crlf": b"---\r\ntype: Note\r\n---\r\nline\r\n",
            "bom": b"\xef\xbb\xbf" + page("bom"),
            "sub dir/caf\u00e9 \u65e5\u672c": page("unicode \u2603"),
            "sub dir/deeper/no-newline": b"---\ntype: Note\n---\nno newline",
            "plain": b"no frontmatter\n",
        }
        for name, content in contents.items():
            self.write(name, content)
        before = tree(self.vault)
        old = os.umask(0o277)
        try:
            result = self.apply(prefixes=[""])
        finally:
            os.umask(old)
        self.assertEqual(result["status"], "published")
        self.assertEqual(tree(self.vault), before)
        self.assert_nothing_published("export")
        files = {str(path.relative_to(self.output)): path for path in self.output.rglob("*") if path.is_file()}
        self.assertEqual(set(files), {f"wiki/{name}.md" for name in contents} | {"export-manifest.json"})
        for name, content in contents.items():
            self.assertEqual(files[f"wiki/{name}.md"].read_bytes(), content, name)
        for path in [self.output, *self.output.rglob("*")]:
            self.assertEqual(path.stat().st_mode & 0o7777, 0o700 if path.is_dir() else 0o600, path)
        raw = files["export-manifest.json"].read_bytes()
        manifest = json.loads(raw)
        self.assertEqual(manifest["version"], 1)
        self.assertEqual({item["page"]: item["sha256"] for item in manifest["pages"]},
                         {f"wiki/{name}.md": hashlib.sha256(content).hexdigest() for name, content in contents.items()})
        for private in (str(self.vault), str(self.root), "leftOut", "planHash"):
            self.assertNotIn(private.encode(), raw)

    def test_determinism(self):
        for name in ("a", "b", "c"):
            self.write(f"p/{name}", body="[[missing]]")
        first = self.build("p/b", "p/a", "p/a", prefixes=["p"])
        second = self.build("p/a", "p/b", prefixes=["p", "p"])
        self.assertEqual(first, second)
        self.apply(prefixes=["p"])
        self.apply(prefixes=["p"], output=self.out / "other")
        self.assertEqual({key: value[0] for key, value in tree(self.output).items()},
                         {key: value[0] for key, value in tree(self.out / "other").items()})
        # The destination and the selection arguments are part of what was approved.
        self.assertNotEqual(self.build(prefixes=["p"], output=self.out / "new")["planHash"],
                            self.build(prefixes=["p"], output=self.out / "new2")["planHash"])
        self.assertNotEqual(self.build("p/a", prefixes=["p"], output=self.out / "new")["planHash"],
                            self.build(prefixes=["p"], output=self.out / "new")["planHash"])

    def test_explicit_approval_and_stale_plans(self):
        source = self.write("p/a", body="[[t]]")
        self.write("t")
        changes = {
            "page edit": lambda: source.write_bytes(page("[[t]] edited")),
            "new match under the prefix": lambda: self.write("p/new"),
            "policy added": lambda: source.write_bytes(page("[[t]]", x__osb__retrieval="no-recall")),
            "policy of a referenced page": lambda: self.write("t", x__osb__retrieval="withdrawn"),
            "removed match": lambda: (self.vault / "wiki/p/new.md").unlink(),
        }
        self.refuses("stale or unconfirmed", self.apply, prefixes=["p"], confirm="0" * 64)
        for name, change in changes.items():
            with self.subTest(name):
                confirm = self.build(prefixes=["p"])["planHash"]
                change()
                self.refuses("stale or unconfirmed", self.apply, prefixes=["p"], confirm=confirm)
                self.assert_nothing_published()

    def test_every_policy_value_and_both_selection_forms(self):
        declarations = {
            "none": ("", True, True),
            "no-recall": ("x-osb-retrieval: no-recall\n", True, True),
            "no-search": ("x-osb-retrieval: no-search\n", True, False),
            "withdrawn": ("x-osb-retrieval: withdrawn\n", False, False),
            "typo": ("x-osb-retrieval: no-serach\n", False, False),
            "key case": ("X-OSB-Retrieval: no-recall\n", False, False),
            "duplicate": ("x-osb-retrieval: no-recall\nx-osb-retrieval: no-recall\n", False, False),
            "broken": ("x-osb-retrieval: no-recall\nbad: [\n", False, False),
        }
        self.write("keep")
        for name, (line, named, prefixed) in declarations.items():
            with self.subTest(name):
                content = f"---\ntype: Note\ntitle: Hidden Title\n{line}---\nbody\n".encode()
                source = self.write("p/target", content)
                digest = hashlib.sha256(content).hexdigest()
                # --prefix: only discoverable pages, the others counted without a name.
                plan = self.build("keep", prefixes=["p"]) if not prefixed else self.build(prefixes=["p"])
                self.assertEqual("p/target" in self.names(plan), prefixed)
                self.assertEqual(plan["leftOut"], 0 if prefixed else 1)
                if not prefixed:
                    for private in ("p/target", digest, "Hidden Title"):
                        self.assertNotIn(private, json.dumps({k: v for k, v in plan.items() if k != "files"}))
                    message = self.refuses("nothing to export.*1 left out", self.build, prefixes=["p"])
                    self.assertNotIn("target", message)
                # --page: readable pages, with a warning for a policy.
                if named:
                    for plan in (self.build("p/target"), self.build("p/target", prefixes=["p"])):
                        self.assertEqual(self.names(plan), ["p/target"])
                        self.assertEqual(plan["leftOut"], 0)
                        expected = [] if name == "none" else [{"code": name, "page": "wiki/p/target.md"}]
                        self.assertEqual(plan["warnings"], expected)
                        self.assertEqual(any("x-osb-retrieval" in n for n in plan["notices"]), name != "none")
                    self.apply("p/target", output=self.out / name)
                    self.assertEqual((self.out / name / "wiki/p/target.md").read_bytes(), source.read_bytes())
                else:
                    for call, prefixes in ((self.build, []), (self.apply, ["p"])):
                        kwargs = {"confirm": "0" * 64} if call == self.apply else {}
                        message = self.refuses("withdrawn", call, "p/target", prefixes=prefixes, **kwargs)
                        self.assertNotIn(digest, message)
                        self.assertNotIn("Hidden Title", message)

    def test_dependency_warnings(self):
        source_id = "source-" + "a" * 24
        self.write("p/a", body="\n".join((
            "[[b]] [same](#here) [[#here]] [[a]]",
            "[[other]] [rel](../topics/other.md) [again](/topics/other.md)",
            "[[hidden]] [h](../topics/hidden.md) [[gone page]] [[twin]] [[Nick]]",
            "[index](../index.md) [folder](../topics/) [[log]] [dot](../.private/x.md)",
            "[raw](../../.raw/note.md) ![[picture.png]] ![i](../../assets/p_(1).png)",
            "[![badge](badge.svg)](b.md) [wrapped",
            "label](../topics/wrapped.md) [web](https://example.com/x.md)",
            "`[[in code]]` <!-- [[in comment]] -->",
        )), related="[[front]]", aliases=["Nick"],
            sources=[{"id": "n1", "resource": "/topics/other.md"}, {"id": source_id, "resource": "../../.raw/s.txt"},
                     {"id": "n2", "resource": "https://example.com"}, {"id": "n3", "resource": "team meeting notes"},
                     {"id": "n4", "resource": "wiki/p/b.md"}, {"id": "n5", "resource": "nowhere.md"},
                     {"id": "n6", "resource": "scan.pdf"}, {"id": "n7", "resource": "../topics/hidden.md"}],
            claims=["claim-one"], superseded_by="/topics/other.md",
            x__evidence__dependencies=[{"page": "wiki/topics/other.md"}, {"page": "wiki/topics/hidden.md"},
                                       {"page": "wiki/topics/absent.md"}, {"page": "wiki/p/b.md"},
                                       {"source": source_id}])
        self.write("p/b", body="[[a]]")
        self.write("topics/other")
        self.write("topics/hidden", x__osb__retrieval="no-search", aliases=["Hidden Alias"])
        self.write("x/twin")
        self.write("y/twin")
        plan = self.build(prefixes=["p"])
        other, ledger = "wiki/topics/other.md", "not-copied"
        out = "not-included"
        self.assertEqual(self.warned(plan), sorted([
            ("asset", "picture.png", "not-copied", None),
            ("asset", "../../assets/p_(1).png", "not-copied", None),
            ("asset", "badge.svg", "not-copied", None),
            ("dependency", other, out, other),
            ("dependency", "wiki/topics/hidden.md", out, None),
            ("dependency", "wiki/topics/absent.md", "missing", None),
            ("ledger", "claim-one", ledger, None),
            ("ledger", source_id, ledger, None),
            ("link", "other", out, other),
            ("link", "../topics/other.md", out, other),
            ("link", "/topics/other.md", out, other),
            ("link", "hidden", out, None),
            ("link", "../topics/hidden.md", out, None),
            ("link", "gone page", "missing", None),
            ("link", "twin", "ambiguous", None),
            ("link", "front", "missing", None),
            ("link", "../index.md", "never-exported", None),
            ("link", "../topics/", "never-exported", None),
            ("link", "log", "never-exported", None),
            ("link", "../.private/x.md", "never-exported", None),
            ("link", "../topics/wrapped.md", "missing", None),
            ("raw", "../../.raw/note.md", "not-copied", None),
            ("raw", "../../.raw/s.txt", "not-copied", None),
            ("source", "/topics/other.md", out, other),
            ("source", "nowhere.md", "missing", None),
            ("source", "scan.pdf", "not-copied", None),
            ("source", "../topics/hidden.md", out, None),
            ("supersession", "/topics/other.md", out, other),
        ]))
        self.assertEqual(self.names(plan), ["p/a", "p/b"])  # nothing is added for a dependency
        self.assertEqual({item["page"] for item in plan["warnings"]}, {"wiki/p/a.md"})
        self.assertEqual(sum(plan["warningTotals"].values()), len(plan["warnings"]))
        self.apply(prefixes=["p"])
        manifest = json.loads((self.output / "export-manifest.json").read_bytes())
        # The copy carries only what its own pages already say.
        self.assertTrue(all(set(item) == {"code", "page", "target"} for item in manifest["warnings"]))
        self.assertEqual(len(manifest["warnings"]), len(plan["warnings"]))

    def test_a_link_shared_with_a_hidden_page_names_no_page(self):
        self.write("a", body="[[twin]]")
        self.write("x/twin")
        self.write("y/twin", x__osb__retrieval="withdrawn")
        self.assertEqual(self.warned(self.build("a")), [("link", "twin", "not-included", None)])

    def test_page_identity_dependencies_and_unreadable_declarations(self):
        self.write("a", x__evidence__dependencies=[{"page": "wiki/old.md", "pageId": "moved"},
                                                   {"page": "wiki/taken.md", "pageId": "gone"}])
        self.write("new", x__page__id="moved")
        self.write("taken", x__page__id="someone-else")
        plan = self.build("a", "new", "taken")
        self.assertEqual(self.warned(plan), [("dependency", "wiki/taken.md", "missing", None)])
        self.write("bad", x__evidence__dependencies="nope", sources="nope", claims="nope")
        self.write("yaml", b"---\ntype: Note\nbad: [\n---\nbody\n")
        plan = self.build("bad", "yaml")
        self.assertEqual({item["target"] for item in plan["warnings"] if item["code"] == "unchecked"},
                         {"x-evidence-dependencies", "sources", "claims", "frontmatter"})
        # PyYAML raises other errors than its own for invalid tagged values.
        for number, value in enumerate(("!!timestamp nope", "!!bool maybe", '!!int ""')):
            self.write(f"tag{number}", f"---\ntype: Note\nbad: {value}\n---\nbody\n".encode())
            self.assertEqual(self.warned(self.build(f"tag{number}")), [("unchecked", "frontmatter", None, None)])

    def test_listed_warnings_are_bounded_and_the_plan_covers_all(self):
        self.write("a", body=" ".join(f"[[m{i:03}]]" for i in range(wiki_export.MAX_SHOWN + 5)), x__osb__retrieval="no-recall")
        plan = self.build("a")
        self.assertEqual(plan["warningTotals"], {"link": wiki_export.MAX_SHOWN + 5, "no-recall": 1})
        self.assertEqual(plan["omittedWarnings"], 5)
        self.assertEqual(len(plan["warnings"]), wiki_export.MAX_SHOWN + 1)
        self.assertEqual(plan["warnings"][0]["code"], "no-recall")
        # A change only in an unlisted warning must still make the plan stale.
        self.write("b", body=" ".join(f"[[m{i:03}]]" for i in range(wiki_export.MAX_SHOWN)) + " [[zz]]")
        confirm = self.build("b")["planHash"]
        self.write("zz", x__osb__retrieval="no-search")
        self.refuses("stale or unconfirmed", self.apply, "b", confirm=confirm)

    def test_output_conflicts(self):
        self.write("a")
        kinds = {
            "file": lambda: self.output.write_bytes(b"mine"),
            "directory": lambda: (self.output.mkdir(), (self.output / "mine").write_bytes(b"mine")),
            "empty directory": lambda: self.output.mkdir(),
            "symlink": lambda: self.output.symlink_to(self.vault),
            "dangling symlink": lambda: self.output.symlink_to(self.root / "nowhere"),
        }
        confirm = self.build("a")["planHash"]
        for name, create in kinds.items():
            with self.subTest(name):
                create()
                before = tree(self.out)
                self.refuses("output already exists", self.build, "a")
                self.refuses("output already exists", self.apply, "a", confirm=confirm)
                self.assertEqual(tree(self.out), before)
                if self.output.is_dir() and not self.output.is_symlink():
                    for child in self.output.iterdir():
                        child.unlink()
                    self.output.rmdir()
                else:
                    self.output.unlink()

    def test_output_location(self):
        self.write("a")
        (self.vault / "exports").mkdir()
        (self.root / "link").symlink_to(self.out)
        (self.root / "vault-link").symlink_to(self.vault)
        (self.root / "file").write_bytes(b"")
        before = tree(self.root)
        for output, pattern in ((self.vault / "new", "outside the vault"),
                                (self.vault / "exports/new", "outside the vault"),
                                (self.vault / "wiki/new", "outside the vault"),
                                (self.root / "link/new", "symlinked"),
                                (self.root / "vault-link/new", "symlinked"),
                                (self.root / "file/new", "symlinked or non-directory"),
                                (self.root / "missing/new", "does not exist")):
            with self.subTest(str(output)):
                self.refuses(pattern, self.build, "a", output=output)
                self.refuses(pattern, self.apply, "a", output=output, confirm="0" * 64)
        if case_insensitive(self.root):
            self.refuses("outside the vault", self.build, "a", output=self.root / "VAULT/new")
        self.assertEqual(tree(self.root), before)

    def test_output_created_during_apply_is_not_replaced(self):
        self.write("a")
        real = wiki_export._rename_new
        kinds = {
            "file": lambda: self.output.write_bytes(b"theirs"),
            "directory": lambda: (self.output.mkdir(), (self.output / "theirs").write_bytes(b"theirs")),
            "empty directory": lambda: self.output.mkdir(),
            "symlink": lambda: self.output.symlink_to(self.vault),
        }
        for name, create in kinds.items():
            with self.subTest(name):
                seen = {}

                def racing(*args):
                    create()
                    seen.update(tree(self.output.parent))
                    real(*args)

                confirm = self.build("a")["planHash"]
                with mock.patch.object(wiki_export, "_rename_new", racing):
                    self.refuses("output appeared", self.apply, "a", confirm=confirm)
                self.assert_nothing_published("export")
                theirs = {key: value for key, value in seen.items() if key.split("/")[0] == "export"}
                self.assertEqual({k: v[:2] for k, v in tree(self.out).items()}, {k: v[:2] for k, v in theirs.items()})
                if self.output.is_dir() and not self.output.is_symlink():
                    for child in self.output.iterdir():
                        child.unlink()
                    self.output.rmdir()
                else:
                    self.output.unlink()

    def test_rollback_after_failures(self):
        self.write("p/a")
        self.write("p/sub/b")
        confirm = self.build(prefixes=["p"])["planHash"]
        real = os.fsync
        for failing in range(1, 4):  # first page, second page, manifest
            calls = []

            def fsync(fd):
                calls.append(fd)
                if len(calls) == failing:
                    raise OSError(28, "No space left on device")
                real(fd)

            with self.subTest(write=failing), mock.patch.object(wiki_export.os, "fsync", fsync):
                with self.assertRaisesRegex(OSError, "No space"):
                    self.apply(prefixes=["p"], confirm=confirm)
                self.assert_nothing_published()
        for error in (OSError("rename failed"), KeyboardInterrupt()):
            with self.subTest(rename=error), mock.patch.object(wiki_export, "_rename_new", side_effect=error):
                with self.assertRaises(type(error)):
                    self.apply(prefixes=["p"], confirm=confirm)
                self.assert_nothing_published()
        self.apply(prefixes=["p"], confirm=confirm)

    def test_parent_fsync_failure_after_publishing_is_reported(self):
        self.write("a")
        confirm = self.build("a")["planHash"]
        real = os.fsync

        def fsync(fd):
            if os.path.samestat(os.fstat(fd), os.stat(self.out)):
                raise OSError("no sync")
            real(fd)

        with mock.patch.object(wiki_export.os, "fsync", fsync):
            self.assertEqual(self.apply("a", confirm=confirm)["status"], "published-durability-unconfirmed")
        self.assertTrue((self.output / "wiki/a.md").exists())

    def test_rollback_removes_only_what_this_run_created(self):
        self.write("a")
        real = wiki_export._Stage.sync

        def intrude(stage):
            real(stage)
            (self.out / stage.name / "wiki/theirs").write_bytes(b"theirs")

        confirm = self.build("a")["planHash"]
        with mock.patch.object(wiki_export._Stage, "sync", intrude):
            message = self.refuses("could not be removed", self.apply, "a", confirm=confirm)
        self.assertIn("staging directory changed", message)
        stage, = os.listdir(self.out)
        self.assertEqual({path.relative_to(self.out / stage).as_posix() for path in (self.out / stage).rglob("*")},
                         {"wiki", "wiki/theirs"})

    def test_rollback_keeps_a_file_that_replaced_a_staged_one(self):
        self.write("a")
        real = wiki_export._Stage.sync

        def replace(stage):
            real(stage)
            other = self.out / stage.name / "wiki/new"
            other.write_bytes(b"theirs")
            other.replace(self.out / stage.name / "wiki/a.md")

        confirm = self.build("a")["planHash"]
        with mock.patch.object(wiki_export._Stage, "sync", replace):
            self.refuses("could not be removed", self.apply, "a", confirm=confirm)
        stage, = os.listdir(self.out)
        self.assertEqual((self.out / stage / "wiki/a.md").read_bytes(), b"theirs")

    def test_changed_staged_bytes_are_refused(self):
        self.write("a")
        real = wiki_export._Stage.sync

        def tamper(stage):
            real(stage)
            (self.out / stage.name / "wiki/a.md").write_bytes(b"tampered")

        confirm = self.build("a")["planHash"]
        with mock.patch.object(wiki_export._Stage, "sync", tamper):
            self.refuses("does not match its source", self.apply, "a", confirm=confirm)
        self.assert_nothing_published()

    def test_source_change_during_apply(self):
        source = self.write("p/a")
        real = wiki_export._Stage.sync
        for name, change in (("edit", lambda: source.write_bytes(page("concurrent"))),
                             ("new match", lambda: self.write("p/new")),
                             ("withdrawn", lambda: source.write_bytes(page(x__osb__retrieval="withdrawn")))):
            with self.subTest(name):
                source.write_bytes(page())

                def during(stage):
                    real(stage)
                    change()

                confirm = self.build(prefixes=["p"])["planHash"]
                with mock.patch.object(wiki_export._Stage, "sync", during):
                    self.refuses("sources changed|nothing to export", self.apply, prefixes=["p"], confirm=confirm)
                self.assert_nothing_published()

    def test_wiki_change_during_a_preview(self):
        self.write("p/a")
        self.write("other/old")  # a folder no selected page is read from
        real = wiki_export._Dependencies.warnings
        for name, change, pattern in (("new page", lambda: self.write("other/new"), "catalog snapshot changed"),
                                      ("new file beside a page", lambda: (self.vault / "wiki/p/x.png").write_bytes(b""),
                                       "directory changed")):
            def during(finder):
                change()
                return real(finder)

            with self.subTest(name), mock.patch.object(wiki_export._Dependencies, "warnings", during):
                self.refuses(pattern, self.build, "p/a")

    def test_secrets_are_refused_without_showing_them(self):
        self.write("p/a", body=f"token {SECRET}")
        for call, kwargs in ((self.build, {}), (self.apply, {"confirm": "0" * 64})):
            message = self.refuses(r"secret-scan: refusing export of wiki/p/a.md.*line 4 \(GitHub token\)",
                                   call, prefixes=["p"], **kwargs)
            self.assertNotIn(SECRET, message)
        self.assert_nothing_published()
        self.write("p/a", body=f"token {SECRET}", secretScan="allow")
        plan = self.build("p/a")
        self.assertEqual(plan["warnings"], [{"code": "secret-scan-allowed", "page": "wiki/p/a.md"}])

    def test_only_visible_pages_are_exported(self):
        for name in ("p/a", "p/index", "p/log", "p/_plan", "p/.hidden", "p/.dir/b", "outside"):
            self.write(name)
        (self.vault / "wiki/p/linked.md").symlink_to(self.vault / "wiki/outside.md")
        os.link(self.write("elsewhere"), self.vault / "wiki/p/hard.md")
        (self.vault / "wiki/p/linked-dir").symlink_to(self.vault / "wiki")
        self.assertEqual(self.names(self.build(prefixes=["p"])), ["p/a"])
        for name in ("p/index", "p/log", "p/_plan", "p/.hidden", "p/.dir/b", "p/linked", "p/hard",
                     "p/linked-dir/outside", "p/absent", "../outside", "p/a.txt"):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.build(name)
        for prefix in ("p/linked-dir", "p/.dir", "p/absent", "p/a.md", ".."):
            with self.subTest(prefix):
                with self.assertRaises(ValueError):
                    self.build(prefixes=[prefix])
        self.refuses("select pages", self.build)

    def test_names_that_differ_only_in_case_or_unicode_form(self):
        self.write("p/Name")
        self.write("p/caf\u00e9")
        for name in ("p/name", "P/Name", "p/cafe\u0301"):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.build(name)
        with self.assertRaises(ValueError):
            self.build(prefixes=["P"])
        if not case_insensitive(self.root):
            self.write("p/name")
            self.refuses("nothing|alias", self.build, "p/Name")
            self.assertEqual(self.names(self.build(prefixes=["p"])), ["p/caf\u00e9"])

    def test_non_utf8_pages(self):
        self.write("p/a")
        self.write("p/raw", NOT_UTF8)
        self.refuses("wiki/p/raw.md: page is not valid UTF-8", self.build, prefixes=["p"])
        self.write("p/raw", b"---\ntype: Note\nx-osb-retrieval: withdrawn\n---\n\xff\n")
        plan = self.build(prefixes=["p"])
        self.assertEqual((self.names(plan), plan["leftOut"]), (["p/a"], 1))

    def test_bounds_refuse_and_never_truncate(self):
        self.write("p/a", body="[[x]] [[y]]")
        self.write("p/b")
        for target, name, value, pattern in (
                (maintenance, "MAX_PAGES", 1, "page limit"),
                (maintenance, "MAX_FILE_BYTES", 20, "size limit"),
                (maintenance, "MAX_BYTES", 40, "size limit"),
                (maintenance, "MAX_SIBLING_ENTRIES", 3, "sibling entry limit"),
                (wiki_export, "MAX_WARNINGS", 1, "warning limit"),
                (wiki_export, "MAX_LINK_WORK", 5, "link scan work limit")):
            with self.subTest(name), mock.patch.object(target, name, value):
                self.refuses(pattern, self.build, prefixes=["p"])
        self.write("p/big", b"x" * (maintenance.MAX_FILE_BYTES + 1))
        self.refuses("256 KiB", self.build, prefixes=["p"])
        self.assert_nothing_published()

    def test_an_unreadable_referenced_page_is_treated_as_hidden(self):
        self.write("a", body="[[big]]")
        self.write("big", b"x" * (maintenance.MAX_FILE_BYTES + 1))
        self.assertEqual(self.warned(self.build("a")), [("link", "big", "not-included", None)])


class CommandTest(Vault):
    def run_cli(self, *args):
        environment = {**os.environ, "HOME": str(self.root / "home"),
                       "OBSIDIAN_AGENT_CONFIG": str(self.root / "home/config.json"), "PYTHONDONTWRITEBYTECODE": "1"}
        environment.pop("OBSIDIAN_VAULT_PATH", None)
        return subprocess.run([sys.executable, str(CLI), "export", *args], env=environment, capture_output=True,
                              text=True, timeout=60)

    def test_preview_apply_and_refusals(self):
        (self.root / "home").mkdir()
        self.write("p/a", body="[[gone]]")
        common = ("--vault", str(self.vault), "--prefix", "wiki/p", "--output", str(self.output), "--json")
        before = tree(self.vault)
        preview = self.run_cli(*common)
        self.assertEqual(preview.returncode, 0, preview.stderr + preview.stdout)
        result = json.loads(preview.stdout)
        self.assertEqual((result["operation"], result["mode"]), ("export", "preview"))
        self.assertNotIn("files", result)
        self.assert_nothing_published()
        for extra in (("--apply",), ("--confirm", result["planHash"]), ("--apply", "--confirm", "x"),
                      ("--apply", "--confirm", "0" * 64)):
            refused = self.run_cli(*common, *extra)
            self.assertEqual(refused.returncode, 1, extra)
            self.assertEqual(list(json.loads(refused.stdout)), ["error"])
            self.assert_nothing_published()
        applied = self.run_cli(*common, "--apply", "--confirm", result["planHash"])
        self.assertEqual(applied.returncode, 0, applied.stdout)
        self.assertEqual(json.loads(applied.stdout)["status"], "published")
        self.assertEqual(tree(self.vault), before)
        self.assertEqual(os.listdir(self.root / "home"), [])  # no state or configuration written
        for args in (("--vault", str(self.vault), "--page", "wiki/p/a.md", "--output", "relative"),
                     ("--vault", str(self.vault), "--page", "wiki/p/a.md", "--output", str(self.out / "x/../y")),
                     ("--vault", str(self.vault), "--page", "wiki/p/a.md", "--output", "/"),
                     ("--page", "wiki/p/a.md", "--output", str(self.out / "none")),
                     ("--vault", str(self.vault), "--page", "wiki/p/a.md")):
            refused = self.run_cli(*args, "--json")
            self.assertEqual(refused.returncode, 1, args)
            self.assertIn("error", json.loads(refused.stdout))
        text = self.run_cli("--vault", str(self.vault), "--page", "wiki/p/a.md", "--output", "relative")
        self.assertEqual((text.returncode, text.stdout), (1, ""))
        self.assertIn("obsidian-second-brain: --output must be", text.stderr)


def measure(runs=5):
    """Preview and apply of a whole synthetic 1,000-page vault: ten folders, five links per page."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        vault = root / "vault"
        total = 0
        for index in range(1000):
            path = vault / f"wiki/g{index % 10}/p{index}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            links = " ".join(f"[[p{(index + step) % 1000}]]" for step in (1, 2, 3))
            content = page(f"# Page {index}\n\n{'Synthetic sentence about one topic. ' * 20}\n\n{links}\n\n"
                           f"[next](../g{(index + 1) % 10}/p{index + 1}.md) ![i](image{index}.png)")
            total += len(content)
            path.write_bytes(content)
        for label, prefixes in (("1,000 pages", ["wiki"]), ("100 of 1,000 pages", ["wiki/g0"])):
            times = {"preview": [], "apply": []}
            for run in range(runs):
                output = root / f"out-{len(prefixes[0])}-{run}"
                start = time.perf_counter()
                plan = wiki_export.build(vault, output, [], prefixes)
                times["preview"].append(time.perf_counter() - start)
                start = time.perf_counter()
                wiki_export.apply(vault, output, [], prefixes, plan["planHash"])
                times["apply"].append(time.perf_counter() - start)
            print(f"{label} (vault {total} bytes, {sum(plan['warningTotals'].values())} warnings): "
                  + ", ".join(f"{name} median {statistics.median(values) * 1000:.0f} ms "
                              f"(max {max(values) * 1000:.0f})" for name, values in times.items()))
        scale = 1 if sys.platform == "darwin" else 1024
        print(f"peak RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale / 2 ** 20:.0f} MiB; "
              f"Python {platform.python_version()}, {platform.platform()}; {runs} runs")


if __name__ == "__main__":
    if "--measure" in sys.argv:
        measure()
    else:
        unittest.main()
