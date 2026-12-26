"""CLI routing compatibility for explicit BM25 updates."""
import contextlib
import io
import json
import os
import signal
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import config_contract
import wiki_lifecycle
from module_loading import load_source

B = load_source("update_cli_bm25", str(ROOT / "scripts/bm25-index.py"))


class UpdateCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()

    def run_main(self, args):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["bm25-index.py", *args]), contextlib.redirect_stdout(out):
            B.main()
        return out.getvalue()

    def test_explicit_update_routes_without_changing_build_or_acknowledgement(self):
        for command in ("build", "update"):
            with self.subTest(command=command), \
                 mock.patch.object(config_contract, "selected_state_agreement", return_value=None) as agreement, \
                 mock.patch.object(wiki_lifecycle, "retrieval_status", return_value={"token": "pending"}), \
                 mock.patch.object(wiki_lifecycle, "acknowledge_retrieval") as acknowledge, \
                 mock.patch.object(B, "build", return_value=3) as build, \
                 mock.patch.object(B, "update", return_value=3) as update:
                output = self.run_main([command, "--vault", str(self.vault)])
                agreement.assert_called_once_with(self.vault, None)
                (update if command == "update" else build).assert_called_once_with(self.vault, None)
                (build if command == "update" else update).assert_not_called()
                acknowledge.assert_called_once_with(self.vault, "pending")
                self.assertEqual(output, "Indexed 3 Markdown pages\n")

    def test_update_passes_custom_output_and_does_not_acknowledge_default_retry(self):
        output_path = Path(".vault-meta/retrieval/custom.json")
        config = self.vault / "config.json"
        with mock.patch.object(config_contract, "selected_state_agreement", return_value=None) as agreement, \
             mock.patch.object(wiki_lifecycle, "retrieval_status", return_value={"token": "pending"}), \
             mock.patch.object(wiki_lifecycle, "acknowledge_retrieval") as acknowledge, \
             mock.patch.object(B, "update", return_value=1) as update:
            self.run_main(["update", "--vault", str(self.vault), "--index", str(output_path), "--config", str(config)])
            agreement.assert_called_once_with(self.vault, config)
            update.assert_called_once_with(self.vault, output_path)
            acknowledge.assert_not_called()

    def test_state_disagreement_and_update_errors_keep_cli_error_contract(self):
        for disagreement, failure in (("state-layout-mismatch", None), (None, ValueError("fixture failure"))):
            with self.subTest(disagreement=disagreement), \
                 mock.patch.object(config_contract, "selected_state_agreement", return_value=disagreement), \
                 mock.patch.object(wiki_lifecycle, "retrieval_status", return_value={}), \
                 mock.patch.object(B, "update", side_effect=failure) as update, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    self.run_main(["update", "--vault", str(self.vault)])
                self.assertEqual(result.exception.code, 1)
                self.assertIn(disagreement or "fixture failure", err.getvalue())
                if disagreement:
                    update.assert_not_called()


class UpdateCliIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()
        self.page = self.vault / "wiki/note.md"
        self.page.write_text("# Apple\n~~hidden quince~~\ncurrent pear\n", encoding="utf-8")
        self.index = self.vault / B.DEFAULT_INDEX
        self.env = {**os.environ, "OBSIDIAN_AGENT_CONFIG": str(self.vault / "no-config.json")}

    def cli(self, command, *, inject=None):
        script = str(ROOT / "scripts/bm25-index.py")
        if inject is None:
            argv = [sys.executable, script]
        else:
            argv = [sys.executable, "-c", inject, script]
        return subprocess.run([*argv, command, "--vault", str(self.vault)],
                              capture_output=True, text=True, env=self.env)

    def successful(self, command):
        result = self.cli(command)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Indexed 1 Markdown pages\n")

    def assert_views(self, current, historical):
        self.assertTrue(B.query(B.load_index(self.index), current))
        self.assertTrue(B.query(B.load_index(self.index, historical=True), historical))

    def test_build_legacy_cache_and_explicit_update_remain_compatible(self):
        self.successful("build")
        data = json.loads(self.index.read_text())
        self.assertIn("contentDigest", data)
        # An older v2 primary lacks the additive digest; its historical pointer stays intact.
        data.pop("contentDigest")
        self.index.write_bytes(B.bm25_history.encode_primary(data, data["history"]))
        self.assert_views("pear", "quince")
        self.page.write_text("# Banana\n~~old walnut~~\ncurrent peach\n", encoding="utf-8")
        self.successful("update")
        self.assertIn("contentDigest", json.loads(self.index.read_text()))
        self.assert_views("peach", "walnut")
        # Existing callers can still force a complete build after an update.
        self.successful("build")
        self.assert_views("peach", "walnut")

    def test_missing_corrupt_and_incompatible_cache_fallback(self):
        for damage in ("missing", "invalid-json", "digest", "incompatible", "history"):
            with self.subTest(damage=damage):
                self.successful("build")
                data = json.loads(self.index.read_text())
                if damage == "missing":
                    self.index.unlink()
                elif damage == "invalid-json":
                    self.index.write_bytes(b"not json")
                elif damage == "history":
                    side = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, data["history"]["slot"]))
                    side.write_bytes(b"broken")
                else:
                    if damage == "digest":
                        data["contentDigest"] = "0" * 64
                    else:
                        data["version"] = -1
                        data["contentDigest"] = B._content_digest(data)
                    self.index.write_bytes(B.bm25_history.encode_primary(data, data["history"]))
                self.successful("update")
                repaired = json.loads(self.index.read_text())
                self.assertEqual(repaired["version"], B.INDEX_VERSION)
                self.assertEqual(repaired["contentDigest"], B._content_digest(repaired))
                self.assert_views("pear", "quince")

    def test_interrupted_cli_update_preserves_generation_and_retry_recovers(self):
        self.successful("build")
        before = self.index.read_bytes()
        data = json.loads(before)
        active = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, data["history"]["slot"]))
        side_before = active.read_bytes()
        self.page.write_text("# Banana\n~~old walnut~~\ncurrent peach\n", encoding="utf-8")
        # Inject the interruption at the last replace while executing the real CLI entry point.
        inject = """import os, runpy, sys
real_replace = os.replace
def fail_primary(src, dst, *args, **kwargs):
    if dst == 'bm25.json':
        raise OSError('simulated interruption')
    return real_replace(src, dst, *args, **kwargs)
os.replace = fail_primary
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = self.cli("update", inject=inject)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("bm25-index: simulated interruption", result.stderr)
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(active.read_bytes(), side_before)
        self.assert_views("pear", "quince")
        self.successful("update")
        self.assert_views("peach", "walnut")

    def test_sigkill_after_sidecar_publication_preserves_stale_pair_and_retry_matches_build(self):
        self.successful("build")
        before = self.index.read_bytes()
        pointer = json.loads(before)["history"]
        active = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, pointer["slot"]))
        inactive = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, 1 - pointer["slot"]))
        active_before = active.read_bytes()
        self.assertFalse(inactive.exists())
        self.page.write_text("# Banana\n~~old walnut~~\ncurrent peach\n", encoding="utf-8")
        inject = """import os, runpy, signal, sys
real_replace = os.replace
def kill_after_sidecar(src, dst, *args, **kwargs):
    result = real_replace(src, dst, *args, **kwargs)
    if dst.startswith('bm25.json.history-'):
        os.kill(os.getpid(), signal.SIGKILL)
    return result
os.replace = kill_after_sidecar
sys.argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        result = self.cli("update", inject=inject)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertTrue(inactive.is_file())  # The inactive replacement completed before the kill.
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(active.read_bytes(), active_before)
        self.assert_views("pear", "quince")  # The old bytes still decode, but are stale.
        cli = load_source("kill_update_search", str(ROOT / "scripts/obsidian-second-brain.py"))
        ordinary = cli.search(self.vault, "pear", 10, hybrid=False)
        self.assertEqual(ordinary["freshness"], "stale")
        response = cli.search(self.vault, "pear", 10, hybrid=False, fresh_only=True)
        self.assertEqual(response["freshness"], "stale")
        self.assertEqual(response["results"], [])

        self.successful("update")
        full = self.vault / ".vault-meta/retrieval/full.json"
        B.build(self.vault, full)
        for historical in (False, True):
            with self.subTest(historical=historical):
                updated = B.load_index(self.index, historical=historical)
                rebuilt = B.load_index(full, historical=historical)
                for data in (updated, rebuilt):
                    for key in ("terms", "aliasTerms"):
                        data[key] = dict(data[key])
                    data.pop("history", None)
                    data.pop("contentDigest", None)
                self.assertEqual(updated, rebuilt)
        self.assert_views("peach", "walnut")


if __name__ == "__main__":
    unittest.main()
