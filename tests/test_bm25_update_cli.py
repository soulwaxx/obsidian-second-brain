"""CLI routing compatibility for explicit BM25 updates."""
import contextlib
import io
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
                 mock.patch.object(B, "update", return_value=3, create=True) as update:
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
             mock.patch.object(B, "update", return_value=1, create=True) as update:
            self.run_main(["update", "--vault", str(self.vault), "--index", str(output_path), "--config", str(config)])
            agreement.assert_called_once_with(self.vault, config)
            update.assert_called_once_with(self.vault, output_path)
            acknowledge.assert_not_called()

    def test_state_disagreement_and_update_errors_keep_cli_error_contract(self):
        for disagreement, failure in (("state-layout-mismatch", None), (None, ValueError("fixture failure"))):
            with self.subTest(disagreement=disagreement), \
                 mock.patch.object(config_contract, "selected_state_agreement", return_value=disagreement), \
                 mock.patch.object(wiki_lifecycle, "retrieval_status", return_value={}), \
                 mock.patch.object(B, "update", side_effect=failure, create=True) as update, \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    self.run_main(["update", "--vault", str(self.vault)])
                self.assertEqual(result.exception.code, 1)
                self.assertIn(disagreement or "fixture failure", err.getvalue())
                if disagreement:
                    update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
