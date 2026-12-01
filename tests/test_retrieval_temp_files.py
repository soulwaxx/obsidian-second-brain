"""Interrupted index builds must not block later builds (BM25 and semantic cache)."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

BM25 = ROOT / "scripts/bm25-index.py"
SEMANTIC = ROOT / "scripts/semantic-chunks.py"
SUFFIX = "-0123456789abcdef.tmp"

# Child that stops after the temp file is fully written, so a SIGKILL leaves it behind.
KILLED_BUILD = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, {scripts!r})
    from module_loading import load_source
    module = load_source("child_build", {script!r})
    def stall(fd):
        print("ready", flush=True)
        time.sleep(60)
    os.fsync = stall
    {call}
""")


def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class TempFileCases:
    """Shared cases; subclasses supply the output name, a build and a killable build."""
    name = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name).resolve()
        (self.vault / "wiki").mkdir()
        (self.vault / "wiki/page.md").write_text("coffee espresso beans roast aroma\n", encoding="utf-8")
        self.cache = self.vault / ".vault-meta/retrieval"
        self.cache.mkdir(parents=True)

    def temps(self):
        return sorted(p.name for p in self.cache.glob(f"{self.name}.*tmp"))

    def spawn_live(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def test_leftover_old_and_dead_pid_temps_do_not_block_and_are_removed(self):
        old = self.cache / f"{self.name}.tmp"
        old.write_text("killed by the pre-fix timeout")
        os.utime(old, (1, 1))
        dead = self.cache / f"{self.name}.{dead_pid()}{SUFFIX}"
        dead.write_text("killed build")
        self.build()
        self.assertFalse(old.exists())
        self.assertFalse(dead.exists())
        self.assertTrue((self.cache / self.name).is_file())
        self.assertEqual(self.temps(), [])

    def test_live_build_temp_and_unrelated_files_are_kept(self):
        live = self.cache / f"{self.name}.{self.spawn_live().pid}{SUFFIX}"
        live.write_text("another build is writing this")
        fresh_old = self.cache / f"{self.name}.tmp"  # a pre-fix build may still hold it
        fresh_old.write_text("recent")
        outside = self.vault / "outside.txt"
        outside.write_text("unchanged")
        link = self.cache / f"{self.name}.{dead_pid()}{SUFFIX}"
        link.symlink_to(outside)
        other_output = self.cache / f"other.json.{dead_pid()}{SUFFIX}"
        other_output.write_text("another output")
        odd = self.cache / f"{self.name}.{dead_pid()}-not-hex.tmp"
        odd.write_text("name does not match")
        directory = self.cache / f"{self.name}.{dead_pid()}-fedcba9876543210.tmp"
        directory.mkdir()
        self.build()
        for kept in (live, fresh_old, other_output, odd):
            self.assertTrue(kept.is_file(), kept.name)
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_text(), "unchanged")
        self.assertTrue(directory.is_dir())

    def test_build_killed_mid_write_does_not_block_next_build(self):
        child = subprocess.Popen([sys.executable, "-c", KILLED_BUILD.format(
            scripts=str(ROOT / "scripts"), script=str(self.script), call=self.child_call)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
        finally:
            child.send_signal(signal.SIGKILL)
            child.wait()
        self.assertEqual(len(self.temps()), 1, self.temps())
        self.build()
        self.assertEqual(self.temps(), [])
        self.assertTrue((self.cache / self.name).is_file())


class Bm25TempFileTests(TempFileCases, unittest.TestCase):
    name = "bm25.json"
    script = BM25

    @property
    def child_call(self):
        return f"module.build({str(self.vault)!r})"

    def build(self):
        subprocess.run([sys.executable, str(BM25), "build", "--vault", str(self.vault)],
                       check=True, capture_output=True, text=True)


class SemanticTempFileTests(TempFileCases, unittest.TestCase):
    name = "chunks.json"
    script = SEMANTIC

    @property
    def child_call(self):
        return f"module.publish_cache({str(self.vault)!r}, {{'version': module.CACHE_VERSION, 'pages': {{}}}})"

    def build(self):
        module = load_source("semantic_temp_files", str(SEMANTIC))
        module.publish_cache(self.vault, {"version": module.CACHE_VERSION, "pages": {}})


if __name__ == "__main__":
    unittest.main()
