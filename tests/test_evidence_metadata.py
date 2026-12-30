"""Page IDs and evidence dependencies are checked on write and reported by maintenance."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import maintenance
import retrieval_policy

VALIDATE = retrieval_policy._VALIDATOR
DEPENDENCIES, PAGE_ID = "x-evidence-dependencies", "x-page-id"
SOURCE = "source-" + "0" * 24


class EvidenceMetadataTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Path(temp.name).resolve() / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        (self.vault / "wiki/index.md").write_text('---\nokf_version: "0.3"\n---\n')

    def write(self, name, meta=""):
        path = self.vault / "wiki" / name
        path.write_text(f"---\ntype: concept\n{meta}---\n\n# Page\n")
        return path

    def test_writes_accept_exactly_what_the_reports_accept(self):
        cases = (
            ("x-page-id: page-1\n", []),
            ("x-page-id: 7\n", [PAGE_ID]),
            ('x-page-id: "bad id"\n', [PAGE_ID]),
            ("x-page-id:\n", [PAGE_ID]),
            ("x-evidence-dependencies: []\n", []),
            (f"x-evidence-dependencies:\n  - page: wiki/a.md\n    pageId: a\n    hash: '{'0' * 64}'\n  - source: {SOURCE}\n", []),
            ("x-evidence-dependencies:\n  - page: wiki/absent.md\n", []),
            ("x-evidence-dependencies:\n  - wiki/a.md\n", [DEPENDENCIES]),
            ("x-evidence-dependencies:\n", [DEPENDENCIES]),
            ("x-evidence-dependencies:\n  - page: ../a.md\n", [DEPENDENCIES]),
            ("x-evidence-dependencies:\n  - page: wiki/a.md\n  - page: wiki/a.md\n", [DEPENDENCIES]),
            ("x-page-id: 7\nx-evidence-dependencies: no\n", [PAGE_ID, DEPENDENCIES]),
            ("title: No evidence keys\n", []),
        )
        for meta, fields in cases:
            for existing in (False, True):
                with self.subTest(meta=meta, existing=existing):
                    result = VALIDATE.validate_file(str(self.write("p.md", meta)), str(self.vault / "wiki"), existing)
                    self.assertEqual([error["field"] for error in result["errors"]], fields)

    def test_a_middleware_copy_outside_the_package_refuses_only_pages_that_use_the_keys(self):
        copy = self.vault.parent / "copy/a/b/c/okf_mw"
        shutil.copytree(ROOT / "skills/wiki/scripts/okf_mw", copy, ignore=shutil.ignore_patterns("__pycache__"))
        run = lambda path: subprocess.run([sys.executable, "-B", str(copy / "validate.py"), str(path)], capture_output=True, text=True)
        self.assertEqual(run(self.write("plain.md")).returncode, 0)
        refused = run(self.write("id.md", "x-page-id: page-1\n"))
        self.assertEqual(refused.returncode, 1)
        self.assertIn("cannot be checked", refused.stderr)

    def test_maintenance_names_the_pages_that_reports_refuse(self):
        self.write("bad.md", "x-page-id: 7\nx-evidence-dependencies: no\n")
        self.write("good.md", "x-page-id: ok\nx-evidence-dependencies:\n  - page: wiki/bad.md\n")
        self.write("one.md", "x-page-id: same\n")
        self.write("two.md", "x-page-id: same\n")
        report = maintenance.report(self.vault, kind="evidence")
        self.assertEqual([(f["page"], f["severity"], f["code"]) for f in report["findings"]], [
            ("wiki/bad.md", "warning", "evidence-invalid-dependencies"),
            ("wiki/bad.md", "warning", "evidence-invalid-page-id"),
            ("wiki/one.md", "warning", "evidence-duplicate-page-id"),
            ("wiki/two.md", "warning", "evidence-duplicate-page-id")])
        self.assertEqual(maintenance.report(self.vault)["total"], 4)

    def test_excluded_pages_are_not_named(self):
        for policy in ("no-search", "withdrawn"):
            with self.subTest(policy=policy):
                self.write("secret.md", f"x-osb-retrieval: {policy}\nx-page-id: same\nx-evidence-dependencies: no\n")
                self.write("open.md", "x-page-id: same\n")
                report = maintenance.report(self.vault)
                self.assertEqual([(f["page"], f["code"]) for f in report["findings"]], [("wiki/open.md", "evidence-duplicate-page-id")])
                self.assertNotIn("secret", str(report))


if __name__ == "__main__":
    unittest.main()
