from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import hashlib
import os
import resource
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

BASELINES = load_source("source_baselines_test", str(ROOT / "scripts/source_baselines.py"))
LEDGER = load_source("source_baselines_ledger_test", str(ROOT / "scripts/evidence_ledger.py"))


class SourceBaselineHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = (Path(self.temp.name) / "source-root").resolve()
        self.root.mkdir()

    def observe(self, asset="asset-one", locator="docs/a.bin", when="2025-01-02T03:04:05+00:00", **kwargs):
        return BASELINES.observe_source("root-notes", asset, self.root, locator, when, **kwargs)

    def test_exact_binary_bytes_and_portable_records(self):
        path = self.root / "docs/a.bin"
        path.parent.mkdir()
        path.write_bytes(b"\x00\xff\x80")
        result = self.observe()
        self.assertEqual(result["observation"]["contentHash"], "sha256:" + __import__("hashlib").sha256(path.read_bytes()).hexdigest())
        self.assertNotIn(str(self.root), str(result))
        self.assertEqual(result["source"]["locator"], "local:root-notes/docs/a.bin")
        self.assertEqual(result["asset"]["id"], "asset-one")
        self.assertEqual(result["observation"]["review"], {"status": "unreviewed"})

    def test_distinct_content_produces_distinct_snapshots_for_same_asset(self):
        path = self.root / "a.txt"
        path.write_bytes(b"one")
        first = self.observe(locator="a.txt", when="2025-01-02T03:04:05+00:00")
        path.write_bytes(b"two")
        second = self.observe(locator="a.txt", when="2025-01-03T03:04:05+00:00")
        self.assertEqual(first["asset"]["id"], second["asset"]["id"])
        self.assertNotEqual(first["source"]["id"], second["source"]["id"])
        self.assertNotEqual(first["observation"]["id"], second["observation"]["id"])

    def test_same_bytes_under_distinct_assets_remain_separate(self):
        (self.root / "a").write_bytes(b"same bytes")
        first = self.observe(asset="asset-one", locator="a")
        second = self.observe(asset="asset-two", locator="a")
        self.assertNotEqual(first["asset"]["id"], second["asset"]["id"])
        self.assertEqual(first["source"]["id"], second["source"]["id"])
        self.assertNotEqual(first["observation"]["id"], second["observation"]["id"])

    def test_explicit_locator_move_keeps_caller_asset_identity(self):
        (self.root / "old").write_bytes(b"same bytes")
        (self.root / "new").write_bytes(b"same bytes")
        old = self.observe(locator="old")
        moved = self.observe(locator="new")
        self.assertEqual(old["asset"]["id"], moved["asset"]["id"])
        self.assertNotEqual(old["source"]["id"], moved["source"]["id"])
        self.assertEqual(old["observation"]["locator"], "old")
        self.assertEqual(moved["observation"]["locator"], "new")

    def test_unsafe_locators_and_symlinked_files_are_refused(self):
        for locator in ("../outside", "/absolute", "a\\b", "a/./b", ".", "./a", "a//b", "a/\x00b"):
            with self.subTest(locator=locator), self.assertRaises(BASELINES.SourceBaselineError):
                self.observe(locator=locator)
        (self.root / "real").write_bytes(b"x")
        try:
            (self.root / "alias").symlink_to(self.root / "real")
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(BASELINES.SourceBaselineError):
            self.observe(locator="alias")

    def test_fifo_is_refused_without_blocking(self):
        try:
            os.mkfifo(self.root / "pipe")
        except (AttributeError, NotImplementedError, OSError):
            self.skipTest("FIFO unavailable")
        with self.assertRaises(BASELINES.SourceBaselineError):
            self.observe(locator="pipe")

    def test_same_file_mutation_during_read_is_refused(self):
        path = self.root / "a"
        path.write_bytes(b"original")
        original_sha256 = BASELINES.hashlib.sha256
        changed = False

        class MutatingHash:
            def __init__(self):
                self.inner = original_sha256()

            def update(self, value):
                nonlocal changed
                self.inner.update(value)
                if not changed:
                    changed = True
                    path.write_bytes(b"changed during read")

            def hexdigest(self):
                return self.inner.hexdigest()

        with mock.patch.object(BASELINES.hashlib, "sha256", side_effect=MutatingHash):
            with self.assertRaises(BASELINES.SourceBaselineError):
                self.observe(locator="a", git=False)

    def test_root_and_parent_remapping_during_read_are_refused(self):
        original_fdopen = BASELINES.os.fdopen
        for remap_parent in (False, True):
            with self.subTest(remap_parent=remap_parent):
                container = Path(self.temp.name) / ("parent-case" if remap_parent else "root-case")
                container.mkdir()
                selected = container / "root" if remap_parent else self.root
                selected.mkdir(exist_ok=True)
                (selected / "a").write_bytes(b"inside")
                outside = Path(self.temp.name) / f"outside-{remap_parent}"
                outside.mkdir()
                (outside / "a").write_bytes(b"outside bytes")
                moved = selected.with_name(selected.name + "-moved")
                calls = 0

                def remapping_fdopen(fd, *args, **kwargs):
                    nonlocal calls
                    stream = original_fdopen(fd, *args, **kwargs)
                    if not calls:
                        calls += 1
                        selected.rename(moved)
                        selected.symlink_to(outside, target_is_directory=True)
                    return stream

                with mock.patch.object(BASELINES.os, "fdopen", side_effect=remapping_fdopen):
                    with self.assertRaises(BASELINES.SourceBaselineError):
                        BASELINES.observe_source("root-notes", "asset-one", selected, "a", "2025-01-02T03:04:05+00:00", git=False)
                if not remap_parent:
                    selected.unlink()
                    moved.rename(selected)

    def test_observed_root_and_parent_disappearance_are_typed_as_changes(self):
        root_mapping = BASELINES._mapping_snapshot(self.root)
        moved_root = self.root.with_name(self.root.name + "-moved")
        original_open = BASELINES.os.open
        fired = False

        def remove_root_before_open(path, *args, **kwargs):
            nonlocal fired
            if Path(path) == self.root and not fired:
                fired = True
                self.root.rename(moved_root)
            return original_open(path, *args, **kwargs)

        try:
            with mock.patch.object(BASELINES.os, "open", side_effect=remove_root_before_open):
                with self.assertRaises(BASELINES.SourceChangedError):
                    BASELINES._inspect_selected(self.root, BASELINES._relative_locator("a"), root_mapping)
        finally:
            if moved_root.exists() and not self.root.exists():
                moved_root.rename(self.root)

        parent = self.root / "docs"
        parent.mkdir()
        (parent / "a").write_bytes(b"x")
        root_mapping = BASELINES._mapping_snapshot(self.root)
        moved_parent = parent.with_name("docs-moved")
        fired = False

        def remove_listed_parent_before_open(path, *args, **kwargs):
            nonlocal fired
            if path == "docs" and kwargs.get("dir_fd") is not None and not fired:
                fired = True
                parent.rename(moved_parent)
            return original_open(path, *args, **kwargs)

        try:
            with mock.patch.object(BASELINES.os, "open", side_effect=remove_listed_parent_before_open):
                with self.assertRaises(BASELINES.SourceChangedError):
                    BASELINES._inspect_selected(self.root, BASELINES._relative_locator("docs/a"), root_mapping)
        finally:
            if moved_parent.exists() and not parent.exists():
                moved_parent.rename(parent)

        with self.assertRaises(BASELINES.SourceBaselineError) as missing:
            self.observe(locator="absent/a")
        self.assertNotIsInstance(missing.exception, BASELINES.SourceChangedError)

    def test_mapping_component_removed_after_enumeration_is_typed_as_change(self):
        moved = self.root.with_name(self.root.name + "-moved")
        original_lstat = BASELINES.Path.lstat
        fired = False

        def remove_listed_component_before_lstat(path):
            nonlocal fired
            if path == self.root and not fired:
                fired = True
                self.root.rename(moved)
            return original_lstat(path)

        try:
            with mock.patch.object(BASELINES.Path, "lstat", remove_listed_component_before_lstat):
                with self.assertRaises(BASELINES.SourceChangedError):
                    BASELINES._mapping_snapshot(self.root)
        finally:
            if moved.exists() and not self.root.exists():
                moved.rename(self.root)

    def test_mapping_unicode_alias_checks_are_opt_in_for_existing_helpers(self):
        parent = self.root.parent
        name = "é-ancestor"
        root = parent / name / "source-root"
        root.mkdir(parents=True)
        alias = unicodedata.normalize("NFD", name)
        self.assertNotEqual(alias, name)
        original_listdir = BASELINES.os.listdir

        def listdir_with_alias(path):
            names = original_listdir(path)
            if isinstance(path, (str, os.PathLike)) and Path(path) == parent:
                return [*names, alias]
            return names

        with mock.patch.object(BASELINES.os, "listdir", side_effect=listdir_with_alias):
            mapping = BASELINES._mapping_snapshot(root)
            BASELINES._assert_mapping(mapping)
            self.assertEqual(BASELINES._absolute_root(root), root)
            with self.assertRaises(BASELINES.SourceBaselineError):
                BASELINES._mapping_snapshot(root, strict_aliases=True)
            with self.assertRaises(BASELINES.SourceBaselineError):
                BASELINES._absolute_root(root, strict_aliases=True)
            with self.assertRaises(BASELINES.SourceBaselineError):
                BASELINES._assert_mapping(mapping, strict_aliases=True)

    def test_parent_symlink_and_root_case_collision_are_refused(self):
        parent = Path(self.temp.name) / "actual-parent"
        root = parent / "root"
        root.mkdir(parents=True)
        (root / "a").write_bytes(b"x")
        alias = Path(self.temp.name) / "parent-alias"
        try:
            alias.symlink_to(parent, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(BASELINES.SourceBaselineError):
            BASELINES.observe_source("root-notes", "asset-one", alias / "root", "a", "2025-01-02T03:04:05+00:00", git=False)
        sibling = parent / "ROOT"
        try:
            sibling.mkdir()
        except OSError:
            self.skipTest("case-distinct sibling cannot be created on this filesystem")
        with self.assertRaises(BASELINES.SourceBaselineError):
            BASELINES.observe_source("root-notes", "asset-one", root, "a", "2025-01-02T03:04:05+00:00", git=False)

    def test_case_collision_and_symlinked_root_are_refused(self):
        (self.root / "Doc").mkdir()
        (self.root / "Doc/a").write_bytes(b"x")
        with self.assertRaises(BASELINES.SourceBaselineError):
            self.observe(locator="doc/a")
        link = Path(self.temp.name) / "root-link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(BASELINES.SourceBaselineError):
            BASELINES.observe_source("root-notes", "asset-one", link, "Doc/a", "2025-01-02T03:04:05+00:00")

    def test_missing_git_is_explicitly_unknown_and_never_embeds_root_path(self):
        (self.root / "a").write_bytes(b"x")
        result = self.observe(locator="a")
        context = result["observation"].get("gitContext", {})
        self.assertEqual(context["selectedBytes"], "unknown")
        self.assertNotIn(str(self.root), str(context))

    def _git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def _committed_repo(self):
        (self.root / "selected.txt").write_bytes(b"committed bytes")
        result = subprocess.run(["git", "init", "--quiet", "-b", "main", str(self.root)], capture_output=True)
        if result.returncode:
            self.skipTest("Git unavailable")
        self._git("config", "user.email", "fixture@example.test")
        self._git("config", "user.name", "Disposable Fixture")
        self._git("add", "selected.txt")
        self._git("commit", "-m", "fixture base")
        return self._git("rev-parse", "HEAD")

    def test_git_query_ignores_callers_repository_environment(self):
        other = self.root.parent / "other-repo"
        other.mkdir()
        for repo in (self.root, other):
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"),
                                          "GIT_WORK_TREE": str(other),
                                          "GIT_INDEX_FILE": str(other / ".git/index")}):
            status, output = BASELINES._git_run(self.root, ["rev-parse", "--show-toplevel"])
        self.assertEqual(status, 0)
        self.assertEqual(Path(os.fsdecode(output).strip()).resolve(), self.root)

    def test_git_observation_ignores_discovery_and_object_store_overrides(self):
        self._committed_repo()
        nested = self.root / "subdirectory"
        nested.mkdir()
        (nested / "example.txt").write_text("selected bytes", encoding="utf-8")
        self._git("add", "subdirectory/example.txt")
        self._git("commit", "-m", "nested fixture")
        head = self._git("rev-parse", "HEAD")
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root),
                                          "GIT_OBJECT_DIRECTORY": str(nested)}):
            result = BASELINES.observe_source("root-notes", "asset-one", nested, "example.txt", "2025-01-02T03:04:05Z")
        self.assertEqual(result["observation"]["gitContext"],
                         {"head": head, "repositoryLocator": "subdirectory/example.txt", "selectedBytes": "equal"})

    def test_git_observation_ignores_callers_pathspec_modes(self):
        self._committed_repo()
        expected = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(expected["selectedBytes"], "equal")
        for setting in ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            with self.subTest(setting=setting), mock.patch.dict(os.environ, {setting: "1"}):
                result = self.observe(locator="selected.txt")["observation"]["gitContext"]
                self.assertEqual(result, expected)

    def test_git_query_accepts_high_pipe_descriptors(self):
        self._committed_repo()
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard < 1200:
            self.skipTest("open descriptor limit below high-FD fixture")
        if soft != resource.RLIM_INFINITY and soft < 1200:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1200, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        with ExitStack() as stack:
            while stack.enter_context(open(os.devnull)).fileno() < 1100:
                pass
            context = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(context["selectedBytes"], "equal")

    def test_git_query_bounds_the_process_and_output(self):
        bin_dir = self.root.parent / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "git"
        shim.write_text("#!/bin/sh\nexec /bin/sleep 30\n")
        shim.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            with mock.patch.object(BASELINES, "_GIT_QUERY_TIMEOUT", 0.1):
                started = time.monotonic()
                with self.assertRaisesRegex(BASELINES.SourceBaselineError, "^git-timeout$"):
                    BASELINES._git_run(self.root, ["rev-parse"])
                self.assertLess(time.monotonic() - started, 5)
            shim.write_text("#!/bin/sh\nprintf 'too many bytes'\n")
            with self.assertRaisesRegex(BASELINES.SourceBaselineError, "^git-output-limit$"):
                BASELINES._git_run(self.root, ["rev-parse"], limit=4)

    def test_git_mapping_error_never_enters_the_observation(self):
        (self.root / "selected.txt").write_text("selection", encoding="utf-8")
        with mock.patch.object(BASELINES, "_repo_mapping",
                               side_effect=BASELINES.SourceBaselineError(f"cannot inspect {self.root}")):
            context = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(context, {"selectedBytes": "unknown", "limitation": "Git context unavailable"})

    def test_git_selected_bytes_clean_dirty_and_unrelated_dirty(self):
        base = self._committed_repo()
        clean = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(clean["head"], base)
        self.assertEqual(clean["selectedBytes"], "equal")
        (self.root / "selected.txt").write_bytes(b"dirty selected bytes")
        dirty = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(dirty["selectedBytes"], "different")
        (self.root / "selected.txt").write_bytes(b"committed bytes")
        (self.root / "unrelated.txt").write_bytes(b"unrelated dirty")
        unrelated = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(unrelated["selectedBytes"], "equal")

    def test_nested_mapped_root_preserves_repository_root_git_path(self):
        repository = self.root / "repository"
        nested = repository / "docs"
        nested.mkdir(parents=True)
        selected = nested / "x.bin"
        selected.write_bytes(b"committed bytes")
        result = subprocess.run(["git", "init", "--quiet", "-b", "main", str(repository)], capture_output=True)
        if result.returncode:
            self.skipTest("Git unavailable")
        def git(*args):
            return subprocess.run(["git", "-C", str(repository), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()
        git("config", "user.email", "fixture@example.test")
        git("config", "user.name", "Disposable Fixture")
        git("add", "docs/x.bin")
        git("commit", "-m", "fixture nested file")
        captured = git("rev-parse", "HEAD")
        context = BASELINES.observe_source("root-notes", "asset-nested", nested, "x.bin",
                                           "2025-01-02T03:04:05Z")["observation"]["gitContext"]
        self.assertEqual(context["head"], captured)
        self.assertEqual(context["repositoryLocator"], "docs/x.bin")
        self.assertEqual(context["selectedBytes"], "equal")
        selected.write_bytes(b"dirty nested bytes")
        dirty = BASELINES.observe_source("root-notes", "asset-nested", nested, "x.bin",
                                         "2025-01-03T03:04:05Z")["observation"]["gitContext"]
        self.assertEqual(dirty["head"], captured)
        self.assertEqual(dirty["repositoryLocator"], "docs/x.bin")
        self.assertEqual(dirty["selectedBytes"], "different")

    def test_partial_clone_git_evidence_never_lazily_fetches(self):
        repository = self.root / "promisor-source"
        repository.mkdir()
        def run(args, env=None, check=True):
            return subprocess.run(args, capture_output=True, text=True, env=env, check=check)
        initialized = run(["git", "init", "--quiet", "-b", "main", str(repository)], check=False)
        if initialized.returncode:
            self.skipTest("Git unavailable")
        source_env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        run(["git", "-C", str(repository), "config", "user.email", "fixture@example.test"], env=source_env)
        run(["git", "-C", str(repository), "config", "user.name", "Disposable Fixture"], env=source_env)
        run(["git", "-C", str(repository), "config", "uploadpack.allowFilter", "true"], env=source_env)
        committed = repository / "selected.bin"
        committed.write_bytes(b"same selected content")
        run(["git", "-C", str(repository), "add", "selected.bin"], env=source_env)
        run(["git", "-C", str(repository), "commit", "-m", "fixture selected blob"], env=source_env)
        commit = run(["git", "-C", str(repository), "rev-parse", "HEAD"], env=source_env).stdout.strip()
        clone = self.root / "partial-clone"
        cloned = run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout",
                      Path(repository).as_uri(), str(clone)], env=source_env, check=False)
        if cloned.returncode:
            self.skipTest("Git local file promisor filtering unavailable")
        clone_env = {**source_env, "GIT_NO_LAZY_FETCH": "1"}
        missing = run(["git", "-C", str(clone), "cat-file", "-e", f"{commit}:selected.bin"],
                      env=clone_env, check=False)
        if missing.returncode == 0:
            self.skipTest("Git clone did not leave the selected blob missing")
        # A working-tree copy can exist even when the captured commit blob is absent.
        selected = clone / "selected.bin"
        selected.write_bytes(b"same selected content")
        def object_snapshot():
            objects = clone / ".git/objects"
            return {path.relative_to(objects).as_posix(): (path.stat().st_size, path.read_bytes())
                    for path in objects.rglob("*") if path.is_file()}
        before = object_snapshot()
        prior_env = os.environ.get("GIT_NO_LAZY_FETCH")
        os.environ["GIT_NO_LAZY_FETCH"] = "0"
        try:
            result = BASELINES.observe_source("root-notes", "asset-partial", clone, "selected.bin",
                                              "2025-01-02T03:04:05Z")
            history = BASELINES.history_availability(clone, commit)
        finally:
            if prior_env is None:
                os.environ.pop("GIT_NO_LAZY_FETCH", None)
            else:
                os.environ["GIT_NO_LAZY_FETCH"] = prior_env
        after = object_snapshot()
        self.assertEqual(after, before)
        context = result["observation"]["gitContext"]
        self.assertEqual(context["selectedBytes"], "unknown")
        self.assertNotIn(context["selectedBytes"], {"equal", "untracked"})
        self.assertEqual(history["status"], "available-ancestor")
        self.assertEqual(object_snapshot(), before)

    def test_git_uses_captured_head_if_head_advances_mid_collection(self):
        captured = self._committed_repo()
        (self.root / "selected.txt").write_bytes(b"committed bytes")
        original_run = BASELINES._git_run
        advanced = False

        def advance_after_head(root, args, **kwargs):
            nonlocal advanced
            result = original_run(root, args, **kwargs)
            if args[:3] == ["rev-parse", "--verify", "HEAD^{commit}"] and not advanced:
                advanced = True
                (self.root / "selected.txt").write_bytes(b"later committed bytes")
                self._git("add", "selected.txt")
                self._git("commit", "-m", "fixture later")
            return result

        with mock.patch.object(BASELINES, "_git_run", side_effect=advance_after_head):
            context = self.observe(locator="selected.txt")["observation"]["gitContext"]
        self.assertEqual(context["head"], captured)
        self.assertEqual(context["selectedBytes"], "equal")

    def test_history_availability_handles_ancestor_rewrite_and_missing(self):
        first = self._committed_repo()
        self._git("commit", "--allow-empty", "-m", "fixture descendant")
        self.assertEqual(BASELINES.history_availability(self.root, first)["status"], "available-ancestor")
        self._git("checkout", "--quiet", "--orphan", "rewritten")
        self._git("branch", "-D", "main")
        self._git("rm", "-rf", ".")
        (self.root / "replacement.txt").write_bytes(b"replacement")
        self._git("add", "replacement.txt")
        self._git("commit", "-m", "fixture rewrite")
        self.assertEqual(BASELINES.history_availability(self.root, first)["status"], "retained-not-ancestor")
        self._git("reflog", "expire", "--expire=now", "--all")
        self._git("gc", "--prune=now")
        self.assertEqual(BASELINES.history_availability(self.root, first)["status"], "unavailable")
        self.assertEqual(BASELINES.history_availability(self.root, None)["status"], "no-commit-recorded")

    def test_unborn_repository_is_reported_as_unknown(self):
        (self.root / "a").write_bytes(b"x")
        initialized = subprocess.run(["git", "init", "--quiet", str(self.root)], capture_output=True)
        if initialized.returncode:
            self.skipTest("Git unavailable")
        result = self.observe(locator="a")
        context = result["observation"].get("gitContext", {})
        self.assertEqual(context["selectedBytes"], "unknown")
        self.assertNotIn(str(self.root), str(context))


if __name__ == "__main__":
    unittest.main()
