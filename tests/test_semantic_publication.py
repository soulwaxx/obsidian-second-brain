"""Concurrent semantic cache publication (BUG-08): a late writer never overwrites a newer replacement.

No sleeps decide an outcome and nothing contacts a service: a competing writer is injected at a named point of
the other writer's publication. A "raw" writer renames a file into place without taking the publication lock; a
"cooperating" writer is ``publish_cache`` itself with no patience, so a held lock shows as ``locked``.
"""
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT / "skills/wiki/scripts/okf_mw"))
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source  # noqa: E402
import state_layout  # noqa: E402

C = load_source("publication_chunks", str(SCRIPTS / "semantic-chunks.py"))
R = load_source("publication_refresh", str(SCRIPTS / "semantic_refresh.py"))

HOLDER = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDONLY)
fcntl.flock(fd, fcntl.LOCK_EX)
print("ready", flush=True)
time.sleep(600)
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home = root / "home"
        self.vault = root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        home.mkdir()
        for name in ("alpha", "beta"):
            self.page(name, f"{name} information.")
        environment = patch.dict(os.environ, {"HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
                                              "XDG_CONFIG_HOME": str(home / "config")})
        environment.start()
        self.addCleanup(patch.stopall)
        self.addCleanup(environment.stop)
        self.model = "fixture"
        self.on_embed = None
        patch.object(C, "model_digest", side_effect=lambda *a, **kw: "digest").start()
        patch.object(C, "embeddings", side_effect=self.embed).start()

    def embed(self, inputs, *args):
        action, self.on_embed = self.on_embed, None
        if action:
            action()
        return [[1., 0.] for _ in inputs]

    def page(self, name, body):
        (self.vault / "wiki" / f"{name}.md").write_text(f"# {name}\n\n{body}\n", encoding="utf-8")

    def exclude(self, name):
        (self.vault / "wiki" / f"{name}.md").write_text(
            f"---\nx-osb-retrieval: no-search\n---\n# {name}\n", encoding="utf-8")

    def path(self, name=C.DEFAULT_CACHE):
        return C._INDEX.safe_output(self.vault, name)

    def cache(self, name=C.DEFAULT_CACHE):
        return json.loads(self.path(name).read_text(encoding="utf-8"))

    def build(self, model=None):
        return C.build(self.vault, "http://127.0.0.1:1", model or self.model)

    def raw_writer(self, name=C.DEFAULT_CACHE):
        """Atomically install another writer's cache, bypassing the lock."""
        path = self.path(name)
        payload = json.dumps({"version": C.CACHE_VERSION, "pages": {}, "by": "newer"}).encode()
        temp = path.with_name(path.name + ".other")
        temp.write_bytes(payload)
        os.rename(temp, path)
        return payload

    def cooperating_writer(self, name=C.DEFAULT_CACHE):
        with patch.object(C, "LOCK_TIMEOUT", 0, create=True):
            try:
                C.publish_cache(self.vault, {"version": C.CACHE_VERSION, "pages": {}, "by": "competitor"}, name)
            except TimeoutError:
                return "locked"
        return "published"

    def during_source_checks(self, action):
        """Run ``action`` once, at the first source read that a publication makes to verify its pages."""
        publish, read = C.publish_cache, C.projection.read_source
        state = {"publishing": False, "action": action}

        def publishing(*args, **kwargs):
            state["publishing"] = True
            try:
                return publish(*args, **kwargs)
            finally:
                state["publishing"] = False

        def reading(path):
            if state["publishing"] and state["action"]:
                pending, state["action"] = state["action"], None
                pending()
            return read(path)

        patchers = [patch.object(C, "publish_cache", publishing), patch.object(C.projection, "read_source", reading)]
        for patcher in patchers:
            patcher.start()
        return state

    def before_call(self, function, filename, action):
        """Run ``action`` once, just before ``os.<function>`` acts on ``filename`` (after every check)."""
        real = getattr(os, function)
        state = {"action": action}

        def wrapper(*args, **kwargs):
            target = args[1] if function == "replace" else args[0]
            if state["action"] and Path(target).name == filename:
                pending, state["action"] = state["action"], None
                state["result"] = pending()
            return real(*args, **kwargs)

        patch.object(os, function, wrapper).start()
        return state

    def assert_no_temps(self):
        self.assertEqual(sorted(p.name for p in self.path().parent.glob("*.tmp")), [])


class PublicationTests(Base):
    def test_a_replacement_installed_during_the_source_checks_is_refused_and_preserved(self):
        self.build()
        data = self.cache()
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer()))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            C.publish_cache(self.vault, data, verify_sources=True)
        self.assertEqual(self.path().read_bytes(), installed[0])
        self.assert_no_temps()

    def test_manual_build_refuses_a_replacement_installed_during_the_source_checks(self):
        self.build()
        self.page("alpha", "alpha changed.")
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer()))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.build()
        self.assertEqual(self.path().read_bytes(), installed[0])
        self.assert_no_temps()

    def test_no_writer_can_publish_between_the_final_checks_and_the_rename(self):
        self.build()
        self.page("alpha", "alpha changed.")
        other = self.before_call("replace", "chunks.json", self.cooperating_writer)
        self.build()
        self.assertEqual(other["result"], "locked")
        self.assertIn("coverage", self.cache())
        self.assertEqual(self.cooperating_writer(), "published", "the lock is released after publication")

    def test_a_waiting_writer_refuses_what_the_lock_holder_published(self):
        self.build()
        data = self.cache()
        installed = []
        holder = os.open(self.path().parent, os.O_RDONLY)
        fcntl.flock(holder, fcntl.LOCK_EX)

        def publish_and_release(_seconds):
            if not installed:
                installed.append(self.raw_writer())
                os.close(holder)

        with patch.object(C.time, "sleep", publish_and_release):
            with self.assertRaisesRegex(ValueError, "concurrent replacement"):
                C.publish_cache(self.vault, data, verify_sources=True)
        self.assertEqual(self.path().read_bytes(), installed[0])
        self.assert_no_temps()

    def test_an_in_progress_migration_refuses_a_late_replacement_of_its_work_file(self):
        self.build("old-model")
        served = self.path().read_bytes()
        self.page("gamma", "unembeddable information.")
        real = C.embed_in_batches

        def embed(values, *args, **kwargs):
            if any("unembeddable" in value for value in values):
                raise C.Deferral("fixture")  # keeps the migration unfinished
            return real(values, *args, **kwargs)

        patch.object(C, "embed_in_batches", embed).start()
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer(C.NEXT_CACHE)))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.build("new-model")
        self.assertEqual(self.path(C.NEXT_CACHE).read_bytes(), installed[0])
        self.assertEqual(self.path().read_bytes(), served)
        self.assert_no_temps()

    def test_a_completing_migration_refuses_a_late_replacement_of_the_served_cache(self):
        self.build("old-model")
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer()))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.build("new-model")
        self.assertEqual(self.path().read_bytes(), installed[0])
        self.assert_no_temps()

    def test_purge_does_not_let_a_writer_in_before_its_rename_and_excluded_pages_stay_out(self):
        self.build()
        self.exclude("beta")
        other = self.before_call("replace", "chunks.json", self.cooperating_writer)
        self.assertEqual(C.purge_excluded(self.vault), 1)
        self.assertEqual(other["result"], "locked")
        self.assertEqual(list(self.cache()["pages"]), ["wiki/alpha.md"])

    def test_a_build_that_started_before_a_purge_cannot_bring_the_excluded_page_back(self):
        self.build()
        self.page("alpha", "alpha changed.")

        def exclude_and_purge():
            # While the build embeds: the lock is free, so the purge publishes.
            self.exclude("beta")
            self.assertEqual(C.purge_excluded(self.vault), 1)

        self.on_embed = exclude_and_purge
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.build()
        self.assertEqual(list(self.cache()["pages"]), ["wiki/alpha.md"])


class CleanupTests(Base):
    def test_a_leftover_from_before_the_build_is_still_discarded(self):
        self.build()
        self.raw_writer(C.NEXT_CACHE)
        self.build()
        self.assertFalse(self.path(C.NEXT_CACHE).exists())

    def test_a_build_keeps_migration_progress_published_while_it_ran(self):
        self.build()
        self.page("alpha", "alpha changed.")
        for label in ("no leftover before", "leftover before"):
            with self.subTest(label):
                if label == "leftover before":
                    self.raw_writer(C.NEXT_CACHE)
                    self.page("alpha", "alpha changed again.")
                published = []
                self.on_embed = lambda: published.append(self.raw_writer(C.NEXT_CACHE))
                self.build()
                self.assertEqual(self.path(C.NEXT_CACHE).read_bytes(), published[0])
                self.path(C.NEXT_CACHE).unlink()

    def test_a_completed_migration_keeps_newer_work_published_while_it_ran(self):
        self.build("old-model")
        published = []
        self.on_embed = lambda: published.append(self.raw_writer(C.NEXT_CACHE))
        self.assertEqual(self.build("new-model")["migration"], "complete")
        self.assertEqual(self.cache()["identity"]["model"], "new-model")
        self.assertEqual(self.path(C.NEXT_CACHE).read_bytes(), published[0])


class RefreshTests(Base):
    def setUp(self):
        super().setUp()
        self.config = self.vault.parent / "config.json"
        self.config.write_text(json.dumps({"vaultPath": str(self.vault), "features": {"semantic": {
            "enabled": True, "refresh": True, "model": self.model, "promptProfile": "none",
            "ollamaUrl": "http://127.0.0.1:1"}}}), encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        (self.vault / ".gitignore").write_text(".vault-meta/\n", encoding="utf-8")
        self.path().parent.mkdir(parents=True)
        # The worker loads its own copy of the builder; hand it the patched one.
        patch.object(R, "load_source", side_effect=lambda name, path:
                     C if name == "refresh_chunks" else load_source(name, path)).start()

    def run_worker(self):
        return R.run(self.vault, self.config)

    def test_refresh_refuses_a_replacement_installed_during_the_source_checks(self):
        self.assertEqual(self.run_worker()["status"], "built")
        self.page("alpha", "alpha changed.")
        (self.vault / "wiki/gamma.md").write_text("# gamma\n\ngamma information.\n", encoding="utf-8")
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer()))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.run_worker()
        self.assertEqual(self.path().read_bytes(), installed[0])

    def test_a_manual_build_cannot_publish_inside_the_refresh_publication(self):
        def manual():
            with patch.object(C, "LOCK_TIMEOUT", 0, create=True):
                try:
                    self.build()
                except TimeoutError:
                    return "locked"
            return "published"

        outcome = self.before_call("replace", "chunks.json", manual)
        self.assertEqual(self.run_worker()["status"], "built")
        self.assertEqual(outcome["result"], "locked")
        self.assertEqual(self.build()["reused"], 2)

    def test_a_current_cache_cleanup_keeps_migration_progress_published_after_the_decision(self):
        self.assertEqual(self.run_worker()["status"], "built")
        self.raw_writer(C.NEXT_CACHE)
        needed, published = R.build_needed, []

        def decide(*args):
            result = needed(*args)
            published.append(self.raw_writer(C.NEXT_CACHE))
            return result

        with patch.object(R, "build_needed", decide):
            self.assertEqual(self.run_worker(), {"status": "current"})
        self.assertEqual(self.path(C.NEXT_CACHE).read_bytes(), published[0])
        self.assertEqual(self.run_worker(), {"status": "current", "discarded": "chunks.next.json"})

    def test_no_migration_can_publish_between_the_cleanup_checks_and_the_removal(self):
        self.assertEqual(self.run_worker()["status"], "built")
        self.raw_writer(C.NEXT_CACHE)
        other = self.before_call("unlink", "chunks.next.json", lambda: self.cooperating_writer(C.NEXT_CACHE))
        self.assertEqual(self.run_worker(), {"status": "current", "discarded": "chunks.next.json"})
        self.assertEqual(other["result"], "locked")


class LockTests(Base):
    def holder(self):
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.path().parent)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        return child

    def test_waiting_is_bounded_and_a_killed_holder_does_not_block_later_runs(self):
        self.build()
        self.raw_writer(C.NEXT_CACHE)
        before = self.path().read_bytes()
        child = self.holder()
        seen = C.work_identity(self.vault)
        with patch.object(C, "LOCK_TIMEOUT", 0.2):
            with self.assertRaisesRegex(TimeoutError, "locked by another publication"):
                C.publish_cache(self.vault, {"version": C.CACHE_VERSION, "pages": {}})
            self.assertFalse(C.discard_migration(self.vault, seen), "cleanup is best-effort")
        self.assertEqual(self.path().read_bytes(), before)
        self.assertTrue(self.path(C.NEXT_CACHE).is_file())
        self.assert_no_temps()
        child.send_signal(signal.SIGKILL)
        child.wait()
        self.assertEqual(self.cooperating_writer(), "published")
        self.assertTrue(C.discard_migration(self.vault, C.work_identity(self.vault)))


class ExternalStateTests(Base):
    def check_owner(self, owner):
        state_layout.create_external(self.vault, owner)
        other = self.before_call("replace", "chunks.json", self.cooperating_writer)
        self.build()
        self.assertEqual(other["result"], "locked")
        self.assertFalse((self.vault / ".vault-meta/retrieval").exists())
        self.assertFalse(self.path().is_relative_to(self.vault))
        self.assertEqual(stat.S_IMODE(self.path().stat().st_mode), 0o600)
        self.page("alpha", "alpha changed.")
        installed = []
        self.during_source_checks(lambda: installed.append(self.raw_writer()))
        with self.assertRaisesRegex(ValueError, "concurrent replacement"):
            self.build()
        self.assertEqual(self.path().read_bytes(), installed[0])
        self.assert_no_temps()

    def test_sync_owner_external(self):
        self.check_owner("external")

    def test_sync_owner_none(self):
        self.check_owner("none")


if __name__ == "__main__":
    unittest.main()
