"""Drive hygiene advisories (conflict copies, online-only pages) and the doctor preview for a missing config.

Disposable dirs, HOME, XDG_STATE_HOME and OBSIDIAN_AGENT_CONFIG only; no real vault, config or Drive folder.
"""
from __future__ import annotations

import builtins
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MW = ROOT / "skills/wiki/scripts/okf_mw"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(MW))
import drive_hygiene as DH  # noqa: E402
import state_layout as SL  # noqa: E402
from module_loading import load_source  # noqa: E402

CLI = ROOT / "scripts/obsidian-second-brain.py"
HOOK = ROOT / "hooks/wiki-session.sh"
LIFECYCLE = ROOT / "scripts/wiki_lifecycle.py"
CLI_MODULE = load_source("drive_hygiene_cli", str(CLI))
PAGE = "---\ntype: note\n---\n\n# Page\n\nBody text.\n"
DATALESS = 0x40000000


def tree(*roots: Path) -> dict[str, tuple[str, int]]:
    snapshot = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted([root, *root.rglob("*")]):
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "dir"
            snapshot[str(path)] = (digest, info.st_mtime_ns)
    return snapshot


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.xdg = self.root / "xdg state"
        self.home.mkdir()
        self.vault = self.root / "My Drive" / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.config = self.root / "cfg" / "properties.json"
        self.config.parent.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg),
                    "OBSIDIAN_AGENT_CONFIG": str(self.config), "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("OBSIDIAN_VAULT_PATH", "WIKI_MIDDLEWARE_DIR"):
            self.env.pop(name, None)
        for name in list(self.env):
            if name.startswith("GIT_"):
                self.env.pop(name)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def page(self, rel: str, text: str = PAGE) -> Path:
        path = self.vault / "wiki" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_config(self, owner=None):
        value = {"vaultPath": str(self.vault)}
        if owner is not None:
            value["sync"] = {"owner": owner}
        self.config.write_text(json.dumps(value), encoding="utf-8")

    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, str(CLI), *args], env=env or self.env, cwd=self.root, text=True, capture_output=True)

    def doctor(self, env=None):
        result = self.run_cli("doctor", "--json", env=env)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return json.loads(result.stdout)

    @staticmethod
    def advisory(report, code):
        return next((item for item in report["sync"]["advisories"] if item["code"] == code), None)


class ConflictCopyTests(Base):
    def test_copy_is_found_only_when_its_base_exists_in_the_same_directory(self):
        self.page("notes.md")
        self.page("notes (1).md")
        self.page("notes (12).md")
        self.page("alone (1).md")  # no alone.md
        self.page("sub/deep.md")
        self.page("sub/deep (2).md")
        self.page("other/deep (3).md")  # deep.md exists only in sub/
        self.page("Upper.md")
        self.page("Upper (1).MD")  # case-insensitive extension
        self.page("odd (a).md")
        self.page("odd.md")
        self.page("pending (1).txt")
        self.page("pending.md")
        self.page(".hidden/h.md")
        self.page(".hidden/h (1).md")
        found = DH.conflict_copies(self.vault)
        self.assertEqual(found["entries"], ["wiki/Upper (1).MD", "wiki/notes (1).md", "wiki/notes (12).md", "wiki/sub/deep (2).md"])
        self.assertEqual((found["count"], found["truncated"]), (4, False))

    def test_base_and_copy_match_across_unicode_normalization_and_keep_their_spelling(self):
        self.page("Cafe\u0301.md")  # NFD base, NFC copy
        self.page("Caf\u00e9 (1).md")
        self.page("R\u00e9sum\u00e9.md")  # NFC base, NFD copy
        self.page("Re\u0301sume\u0301 (2).md")
        self.assertEqual(DH.conflict_copies(self.vault)["entries"],
                         ["wiki/Caf\u00e9 (1).md", "wiki/Re\u0301sume\u0301 (2).md"])

    def test_a_plain_page_name_and_an_empty_wiki_are_not_conflicts(self):
        self.assertEqual(DH.conflict_copies(self.vault)["entries"], [])
        self.page("page.md")
        self.page("page (1) draft.md")
        self.assertEqual(DH.conflict_copies(self.vault)["entries"], [])
        self.assertEqual(DH.conflict_copies(self.root / "missing vault"), {"entries": [], "count": 0, "truncated": False})

    def test_the_list_is_sorted_and_bounded(self):
        for index in range(DH.LIMIT + 5):
            self.page(f"p{index:03d}.md")
            self.page(f"p{index:03d} (1).md")
        found = DH.conflict_copies(self.vault)
        self.assertEqual(len(found["entries"]), DH.LIMIT)
        self.assertEqual((found["count"], found["truncated"]), (DH.LIMIT + 5, True))
        self.assertEqual(found["entries"], sorted(found["entries"]))
        self.assertEqual(found["entries"][0], "wiki/p000 (1).md")

    def test_symlinks_are_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "a.md").write_text(PAGE)
        (outside / "a (1).md").write_text(PAGE)
        (self.vault / "wiki/linked").symlink_to(outside, target_is_directory=True)
        self.page("real.md")
        (self.vault / "wiki/real (1).md").symlink_to(outside / "a.md")  # a symlinked copy is not a page
        self.assertEqual(DH.conflict_copies(self.vault)["entries"], [])
        # A symlinked wiki directory is refused by the shared walk: nothing is reported, nothing is followed.
        real_wiki = self.root / "real-wiki"
        (self.vault / "wiki").rename(real_wiki)
        (real_wiki / "linked").unlink()
        (real_wiki / "real (1).md").unlink()
        (real_wiki / "real (1).md").write_text(PAGE)
        (self.vault / "wiki").symlink_to(real_wiki, target_is_directory=True)
        self.assertEqual(DH.conflict_copies(self.vault)["entries"], [])

    def test_conflict_copy_pages_checks_only_the_given_pages(self):
        self.page("x.md")
        self.page("x (1).md")
        self.page("y (1).md")
        self.page("z.md")
        self.page("sub/q.md")
        self.page("sub/q (4).md")
        self.assertEqual(DH.conflict_copy_pages(self.vault, ["wiki/x (1).md", "wiki/y (1).md", "wiki/z.md", "wiki/gone (1).md", "wiki/sub/q (4).md"]),
                         ["wiki/sub/q (4).md", "wiki/x (1).md"])
        with mock.patch.object(DH.bm25_sources, "scan", side_effect=AssertionError("no directory walk")):
            self.assertEqual(DH.conflict_copy_pages(self.vault, ["wiki/x (1).md"]), ["wiki/x (1).md"])

    def test_lifecycle_commands_run_without_the_middleware_folder(self):
        package = self.root / "package"
        shutil.copytree(Path(DH.__file__).parent, package / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        self.page("x.md")
        result = subprocess.run([sys.executable, str(package / "scripts/wiki_lifecycle.py"), "pending", "--vault", str(self.vault)],
                                capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "clean"), result.stderr)

    def test_conflict_copy_pages_match_like_the_full_scan_on_an_exact_spelling_filesystem(self):
        self.page("Cafe\u0301.md")  # NFD base, NFC copy
        self.page("Caf\u00e9 (1).md")
        self.page("Upper.md")
        self.page("upper (1).md")
        real = os.lstat

        def exact(path, *args, **kwargs):  # Linux resolves neither spelling to the other; macOS does
            if Path(path).name not in os.listdir(Path(path).parent):
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        copies = ["wiki/Caf\u00e9 (1).md", "wiki/upper (1).md"]
        with mock.patch.object(DH.os, "lstat", exact):
            self.assertEqual(DH.conflict_copy_pages(self.vault, copies), copies)
        self.assertEqual(DH.conflict_copies(self.vault)["entries"], copies)


class OnlineOnlyTests(Base):
    @staticmethod
    def fake_lstat(flagged: set[str]):
        real = os.lstat

        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if os.path.basename(os.fspath(path)) in flagged:
                return types.SimpleNamespace(st_mode=info.st_mode, st_flags=info.st_flags | DATALESS if hasattr(info, "st_flags") else DATALESS)
            return info
        return lstat

    def darwin(self):
        return mock.patch.object(DH, "sys", types.SimpleNamespace(platform="darwin"))

    def test_pages_with_sf_dataless_are_reported_and_others_are_not(self):
        self.page("cloud.md")
        self.page("sub/remote.md")
        self.page("local.md")
        with self.darwin(), mock.patch.object(DH.os, "lstat", self.fake_lstat({"cloud.md", "remote.md"})):
            found = DH.online_only_pages(self.vault)
        self.assertEqual(found, {"entries": ["wiki/cloud.md", "wiki/sub/remote.md"], "count": 2, "truncated": False})
        with self.darwin():
            self.assertEqual(DH.online_only_pages(self.vault)["entries"], [], "real local files carry no SF_DATALESS")

    def test_no_page_is_opened_during_the_scan(self):
        self.page("cloud.md")
        self.page("local.md")
        real_os_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            if not flags & getattr(os, "O_DIRECTORY", 0):
                raise AssertionError(f"a file was opened: {path}")
            return real_os_open(path, flags, *args, **kwargs)

        with self.darwin(), mock.patch.object(DH.os, "lstat", self.fake_lstat({"cloud.md"})), \
                mock.patch.object(builtins, "open", side_effect=AssertionError("open() called")), \
                mock.patch.object(os, "open", guarded_open):
            self.assertEqual(DH.online_only_pages(self.vault)["entries"], ["wiki/cloud.md"])
            DH.conflict_copies(self.vault)

    def test_it_is_not_applicable_off_macos(self):
        self.page("cloud.md")
        for platform in ("linux", "win32"):
            with mock.patch.object(DH, "sys", types.SimpleNamespace(platform=platform)), \
                    mock.patch.object(DH.os, "lstat", self.fake_lstat({"cloud.md"})):
                self.assertIsNone(DH.online_only_pages(self.vault))

    def test_the_list_is_bounded_but_the_count_is_not(self):
        names = {f"p{index:03d}.md" for index in range(DH.LIMIT + 3)}
        for name in names:
            self.page(name)
        with self.darwin(), mock.patch.object(DH.os, "lstat", self.fake_lstat(names)):
            found = DH.online_only_pages(self.vault)
        self.assertEqual((len(found["entries"]), found["count"], found["truncated"]), (DH.LIMIT, DH.LIMIT + 3, True))


class DoctorAdvisoryTests(Base):
    def setUp(self):
        super().setUp()
        self.page("index.md", "# Index\n")
        self.page("notes.md")
        self.page("notes (1).md")

    def configure(self, owner):
        self.write_config(owner)
        if owner in SL.EXTERNAL_OWNERS:
            SL.create_external(self.vault, owner)

    def test_conflict_copies_are_advised_for_external_only(self):
        for owner in ("obsidian-git", "none"):
            with self.subTest(owner=owner):
                self.configure(owner)
                self.assertIsNone(self.advisory(self.doctor(), "conflict-copies"))
                self.assertIsNone(self.advisory(self.doctor(), "online-only-pages"))
        self.configure("external")
        before = tree(self.vault, self.xdg, self.config.parent)
        report = self.doctor()
        advisory = self.advisory(report, "conflict-copies")
        self.assertEqual(advisory["entries"], ["wiki/notes (1).md"])
        self.assertIs(advisory["truncated"], False)
        self.assertIn("reconcile each copy with its base page and delete the copy", advisory["detail"])
        text = self.run_cli("doctor").stdout
        self.assertIn("Advisory conflict-copies:", text)
        self.assertIn("  wiki/notes (1).md", text)
        self.assertEqual(tree(self.vault, self.xdg, self.config.parent), before, "doctor wrote something")

    def test_a_clean_external_vault_has_no_advisory(self):
        (self.vault / "wiki/notes (1).md").unlink()
        self.configure("external")
        self.assertEqual(self.doctor()["sync"]["advisories"], [])

    def test_online_only_pages_are_advised_for_external_only(self):
        config = {"vaultPath": str(self.vault), "sync": {"owner": "external"}}
        with mock.patch.object(DH, "online_only_pages", return_value={"entries": ["wiki/notes.md"], "count": 1, "truncated": False}):
            advisories = CLI_MODULE.sync_report(config, None, self.vault)["advisories"]
            self.assertEqual([item["code"] for item in advisories], ["conflict-copies", "online-only-pages"])
            advisory = advisories[1]
            self.assertEqual((advisory["count"], advisory["entries"], advisory["truncated"]), (1, ["wiki/notes.md"], False))
            self.assertIn('"Available offline"', advisory["detail"])
            for owner in ("obsidian-git", "none"):
                other = CLI_MODULE.sync_report({"vaultPath": str(self.vault), "sync": {"owner": owner}}, None, self.vault)
                self.assertEqual([item["code"] for item in other["advisories"]], [])
        with mock.patch.object(DH, "online_only_pages", return_value=None):  # not applicable off macOS
            advisories = CLI_MODULE.sync_report(config, None, self.vault)["advisories"]
            self.assertEqual([item["code"] for item in advisories], ["conflict-copies"])
        with mock.patch.object(DH, "online_only_pages", return_value={"entries": [], "count": 0, "truncated": False}):
            self.assertEqual([item["code"] for item in CLI_MODULE.sync_report(config, None, self.vault)["advisories"]], ["conflict-copies"])


class DoctorOrderingTests(Base):
    """Doctor's freshness check opens pages (and on a streaming drive downloads them), so the lstat-only scan comes first."""

    def test_the_online_only_advisory_survives_an_existing_index(self):
        self.page("index.md", "# Index\n")
        self.page("notes.md")
        self.write_config("external")
        SL.create_external(self.vault, "external")
        built = subprocess.run([sys.executable, str(ROOT / "scripts/bm25-index.py"), "build", "--vault", str(self.vault)],
                               env=self.env, cwd=self.root, text=True, capture_output=True)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        online_only = {"notes.md"}  # "downloaded" (no longer flagged) as soon as anything reads the pages
        real_lstat, real_freshness = os.lstat, CLI_MODULE.freshness

        class Flagged:
            def __init__(self, info):
                self.info = info

            def __getattr__(self, name):
                if name == "st_flags":  # Linux stat results have no st_flags
                    return getattr(self.info, name, 0) | DATALESS
                return getattr(self.info, name)

        def lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            return Flagged(info) if os.path.basename(os.fspath(path)) in online_only else info

        def downloading_freshness(*args, **kwargs):
            online_only.clear()
            return real_freshness(*args, **kwargs)

        config = json.loads(self.config.read_text())
        with mock.patch.object(DH, "sys", types.SimpleNamespace(platform="darwin")), mock.patch.object(os, "lstat", lstat), \
                mock.patch.object(CLI_MODULE, "freshness", downloading_freshness):
            report = CLI_MODULE.doctor(self.config, config, None, self.vault, okf_upgrade=False)
        self.assertTrue(report["readiness"]["diagnostics"]["retrieval"]["indexExists"])
        self.assertEqual(online_only, set(), "doctor's freshness check ran (and 'downloaded' the page)")
        advisory = self.advisory(report, "online-only-pages")
        self.assertIsNotNone(advisory)
        self.assertEqual(advisory["entries"], ["wiki/notes.md"])
        self.assertIn("freshness check reads page contents", advisory["detail"])
        self.assertIn("\"Available offline\"", advisory["detail"])
        self.assertNotIn("never downloads", advisory["detail"])


class FinalizeNoticeTests(Base):
    def setUp(self):
        super().setUp()
        self.page("seed.md")
        self.page("x.md")
        self.write_config("external")
        SL.create_external(self.vault, "external")

    def hook(self, command, event):
        result = subprocess.run(["bash", str(HOOK), command], input=json.dumps(event), text=True, capture_output=True,
                                env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def lifecycle(self, command, *args):
        result = subprocess.run([sys.executable, str(LIFECYCLE), command, "--vault", str(self.vault), *args],
                                text=True, capture_output=True, env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def captured_page(self, rel: str, owner="sess", tool="t1"):
        path = self.vault / "wiki" / rel
        self.lifecycle("capture", "--cwd", str(self.vault), "--path", str(path), "--owner", owner, "--tool", tool)
        path.write_text(PAGE, encoding="utf-8")
        self.lifecycle("record", "--cwd", str(self.vault), "--path", str(path), "--owner", owner, "--tool", tool,
                       "--validator", str(MW / "validate.py"))

    def detect(self):
        return json.loads(self.lifecycle("detect", "--middleware", str(MW), "--owner", "sess"))

    def test_a_captured_conflict_copy_is_noticed_in_an_external_vault(self):
        self.captured_page("x (1).md")
        self.captured_page("lonely (1).md")  # no base page: not a conflict copy
        self.captured_page("fresh.md")
        result = self.detect()
        self.assertEqual(result["status"], "synced")
        self.assertIsNone(result["modelNotice"])
        self.assertIn("1 page(s) written in this run look like cloud-drive conflict copies of an existing page (wiki/x (1).md); "
                      "reconcile each copy with its base page and delete the copy.", result["summary"])
        self.assertNotIn("lonely", result["summary"])
        # The page itself is finalized, never refused.
        self.assertIn("x%20%281%29.md", (self.vault / "wiki/log.md").read_text())

    def test_no_notice_for_a_normal_run_or_for_a_vault_that_keeps_state_inside(self):
        self.captured_page("fresh.md")
        self.assertIsNone(self.detect()["summary"])
        plain = self.root / "plain"
        (plain / "wiki").mkdir(parents=True)
        (plain / "wiki/x.md").write_text(PAGE)
        self.vault = plain  # obsidian-git layout: no marker for this vault
        self.captured_page("x (1).md")
        result = self.detect()
        self.assertEqual(result["status"], "synced")
        self.assertIsNone(result["summary"])

    def test_the_stop_hook_reports_it_with_the_out_of_band_summary(self):
        self.hook("start", {"session_id": "sess", "source": "startup"})
        self.hook("bash-pre", {"session_id": "sess", "cwd": str(self.vault), "tool_input": {"command": "true"}})
        page = self.vault / "wiki/x (1).md"
        event = {"session_id": "sess", "tool_use_id": "tool-1", "tool_name": "Write", "tool_input": {"file_path": str(page), "content": PAGE}}
        self.hook("prewrite", event)
        page.write_text(PAGE, encoding="utf-8")
        self.hook("postwrite", event)
        stop = self.hook("stop", {"session_id": "sess"})
        message = json.loads(stop.stdout.strip().splitlines()[-1])["systemMessage"]
        self.assertIn("conflict copies", message)
        self.assertIn("wiki/x (1).md", message)


class PreviewConfigureActionTests(Base):
    def setUp(self):
        super().setUp()
        self.page("index.md", "# Index\n")
        self.page("coffee.md")
        self.config = self.root / "cfg" / "missing.json"  # no config exists
        self.env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)

    def install_plugin(self, enabled=True):
        plugin = self.vault / ".obsidian/plugins/obsidian-git"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "manifest.json").write_text(json.dumps({"id": "obsidian-git", "version": "2.39.0"}), encoding="utf-8")
        (self.vault / ".obsidian/community-plugins.json").write_text(json.dumps(["obsidian-git"] if enabled else []), encoding="utf-8")

    def git_init(self, path: Path):
        subprocess.run(["git", "init", "-q", str(path)], check=True, env=self.env)

    def configure_action(self, env=None):
        result = self.run_cli("doctor", "--json", "--vault", str(self.vault), env=env)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["readiness"]["stage"], report["readiness"]["reason"]), ("workflow", "config-missing"))
        return report["readiness"]["nextActions"]

    def test_a_git_worktree_with_the_plugin_gets_a_runnable_preview_with_the_git_owner(self):
        self.install_plugin()
        self.git_init(self.vault)
        [action] = self.configure_action()
        self.assertEqual(action["code"], "preview-configure")
        self.assertEqual(action["argv"][2:], ["setup", "--vault", str(self.vault), "--configure", "--sync-owner", "obsidian-git"])
        self.assertEqual((action["manual"], action["mutates"]), (False, False))
        self.assertNotIn("choices", action)
        self.assertNotIn("--apply", action["argv"])
        before = tree(self.root)
        result = subprocess.run(action["argv"], env={**self.env, **action["env"]}, cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r"(?m)^Plan hash: [0-9a-f]{64}$")
        self.assertEqual(tree(self.root), before, "the preview wrote something")

    def test_a_plain_directory_gets_a_manual_action_that_leaves_the_owner_to_the_user(self):
        self.install_plugin()
        [action] = self.configure_action()
        self.assertEqual(action["code"], "preview-configure")
        self.assertEqual(action["argv"][2:], ["setup", "--vault", str(self.vault), "--configure", "--sync-owner"])
        self.assertEqual((action["manual"], action["mutates"]), (True, False))
        self.assertEqual(action["choices"], ["obsidian-git", "external", "none"])
        self.assertIn("choose obsidian-git, external or none", action["summary"])
        self.assertNotIn("--apply", action["argv"])

    def test_a_vault_inside_another_repository_is_not_a_worktree_root(self):
        repo = self.root / "My Drive"
        self.git_init(repo)
        self.install_plugin()
        [action] = self.configure_action()
        self.assertTrue(action["manual"], action)
        self.assertEqual(action["argv"][-1], "--sync-owner")

    def test_plugin_problems_with_a_git_worktree_fall_back_to_the_manual_action(self):
        self.git_init(self.vault)
        action = CLI_MODULE._next_actions("config-missing", self.vault, self.config)[0]
        self.assertTrue(action["manual"] and action["argv"][-1] == "--sync-owner", action)  # plugin missing
        self.install_plugin(enabled=False)
        action = CLI_MODULE._next_actions("config-missing", self.vault, self.config)[0]
        self.assertTrue(action["manual"] and action["argv"][-1] == "--sync-owner", action)  # plugin disabled
        self.install_plugin()
        action = CLI_MODULE._next_actions("config-missing", self.vault, self.config)[0]
        self.assertEqual((action["manual"], action["argv"][-2:]), (False, ["--sync-owner", "obsidian-git"]))

    def test_other_reasons_keep_their_preview_without_an_owner(self):
        for reason in ("config-vault-null", "cache-exclusions-ineffective"):
            action = CLI_MODULE._next_actions(reason, self.vault, self.config)[0]
            self.assertEqual((action["code"], action["manual"], action["argv"][-1]), ("preview-configure", False, "--configure"))

    def test_a_preview_blocker_still_replaces_the_action(self):
        self.install_plugin()
        self.git_init(self.vault)
        empty = self.root / "no-binaries"
        empty.mkdir()
        self.assertEqual([action["code"] for action in self.configure_action({**self.env, "PATH": str(empty)})], ["install-git"])


if __name__ == "__main__":
    unittest.main()
