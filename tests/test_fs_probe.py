#!/usr/bin/env python3
"""Filesystem capability probe (scripts/fs_probe.py) and `doctor --probe-filesystem`.

Every directory is a disposable temporary fixture; the user's real config and vault are never read.
"""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/obsidian-second-brain.py"
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source  # noqa: E402

FS_PROBE = load_source("test_fs_probe_module", str(ROOT / "scripts/fs_probe.py"))
CLI_MODULE = load_source("test_fs_probe_cli", str(CLI))

CHECK_NAMES = {"exclusiveCreate", "hardLink", "atomicReplace", "inodeStableAcrossReplace", "noFollowDirFd",
               "flockExclusive", "fsyncDir", "datalessFlag"}


class FsProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.target = self.root / "target"
        self.target.mkdir()
        (self.target / "existing.txt").write_text("keep", encoding="utf-8")
        self.config = self.root / "cfg" / "properties.json"
        self.config.parent.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(self.root / "empty-home")
        env["OBSIDIAN_AGENT_CONFIG"] = str(self.config)
        env.pop("OBSIDIAN_VAULT_PATH", None)
        self.env = env

    def tearDown(self):
        self.temp.cleanup()

    def listing(self):
        return sorted(path.name for path in self.target.iterdir())

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), *args], cwd=self.root, env=self.env, text=True, capture_output=True)

    def test_probe_reports_every_check_and_leaves_the_directory_unchanged(self):
        before = self.listing()
        result = FS_PROBE.probe(self.target)
        self.assertEqual(self.listing(), before)
        json.dumps(result)
        self.assertEqual((result["schemaVersion"], result["directory"], result["platform"]), (1, str(self.target), sys.platform))
        self.assertEqual(set(result["checks"]), CHECK_NAMES)
        for name, check in result["checks"].items():
            self.assertEqual(set(check), {"ok", "detail"}, name)
            self.assertIn(check["ok"], (True, False, None), name)
            self.assertTrue(check["detail"], name)
        failed = {name: check["detail"] for name, check in result["checks"].items() if check["ok"] is False}
        self.assertEqual(failed, {})
        self.assertTrue(result["allOk"])
        self.assertTrue(result["cleanup"]["ok"])
        dataless = result["checks"]["datalessFlag"]
        if sys.platform == "darwin":
            self.assertTrue(dataless["ok"])
            self.assertIn("not that Drive placeholders set it", dataless["detail"])
        else:
            self.assertIsNone(dataless["ok"])

    def test_refuses_symlink_missing_and_non_directory(self):
        link = self.root / "link"
        link.symlink_to(self.target, target_is_directory=True)
        plain = self.root / "plain.txt"
        plain.write_text("x", encoding="utf-8")
        for path, text in ((link, "symlink"), (self.root / "missing", "does not exist"), (plain, "not a directory")):
            with self.subTest(path=path.name), self.assertRaisesRegex(FS_PROBE.ProbeError, text):
                FS_PROBE.probe(path)
        self.assertEqual(self.listing(), ["existing.txt"])

    def test_refuses_a_directory_it_cannot_write(self):
        readonly = self.root / "readonly"
        readonly.mkdir(mode=0o500)
        try:
            if os.access(readonly, os.W_OK):
                self.skipTest("running with permission to write read-only directories")
            with self.assertRaisesRegex(FS_PROBE.ProbeError, "cannot create the probe subdirectory"):
                FS_PROBE.probe(readonly)
        finally:
            readonly.chmod(0o700)

    def test_a_failing_check_is_isolated_and_cleanup_still_runs(self):
        with mock.patch.object(os, "link", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
            result = FS_PROBE.probe(self.target)
        checks = result["checks"]
        self.assertIs(checks["hardLink"]["ok"], False)
        self.assertIn("EPERM", checks["hardLink"]["detail"])
        self.assertFalse(result["allOk"])
        for name in CHECK_NAMES - {"hardLink"}:
            self.assertIsNot(checks[name]["ok"], False, f"{name}: {checks[name]['detail']}")
        self.assertEqual(self.listing(), ["existing.txt"])

    def test_a_failed_cleanup_fails_the_probe_and_names_the_leftover(self):
        with mock.patch.object(FS_PROBE.shutil, "rmtree", side_effect=OSError(errno.EACCES, "Permission denied")):
            result = FS_PROBE.probe(self.target)
        leftovers = [name for name in self.listing() if name.startswith(".osb-fs-probe-")]
        self.assertEqual(len(leftovers), 1)
        self.assertTrue(all(check["ok"] is not False for check in result["checks"].values()), result["checks"])
        self.assertIs(result["cleanup"]["ok"], False)
        self.assertIn(str(self.target / leftovers[0]), result["cleanup"]["detail"])
        self.assertIs(result["allOk"], False)

    def test_fs_probe_cli_prints_json_and_reports_refusals(self):
        script = ROOT / "scripts/fs_probe.py"
        ok = subprocess.run([sys.executable, str(script), "--dir", str(self.target)], text=True, capture_output=True)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertTrue(json.loads(ok.stdout)["allOk"])
        refused = subprocess.run([sys.executable, str(script), "--dir", str(self.root / "missing")], text=True, capture_output=True)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(refused.stdout, "")
        self.assertIn("does not exist", refused.stderr)
        self.assertEqual(self.listing(), ["existing.txt"])

    def test_doctor_flag_requires_doctor(self):
        result = self.run_cli("search", "anything", "--probe-filesystem", str(self.target))
        self.assertEqual(result.returncode, 2)
        self.assertIn("--probe-filesystem requires doctor", result.stderr)
        self.assertEqual(self.listing(), ["existing.txt"])

    def test_doctor_with_flag_includes_the_probe(self):
        result = self.run_cli("doctor", "--json", "--probe-filesystem", str(self.target))
        self.assertIn(result.returncode, (0, 1), result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(set(report["filesystemProbe"]["checks"]), CHECK_NAMES)
        self.assertTrue(report["filesystemProbe"]["allOk"])
        self.assertEqual(self.listing(), ["existing.txt"])
        refused = json.loads(self.run_cli("doctor", "--json", "--probe-filesystem", str(self.root / "missing")).stdout)
        self.assertIn("does not exist", refused["filesystemProbe"]["error"])
        self.assertFalse(refused["filesystemProbe"]["allOk"])

    def test_doctor_without_the_flag_never_probes(self):
        report = json.loads(self.run_cli("doctor", "--json").stdout)
        self.assertNotIn("filesystemProbe", report)
        with mock.patch.object(CLI_MODULE, "add_filesystem_probe") as probe, \
                mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(sys, "argv", ["obsidian-second-brain", "doctor", "--json"]), \
                mock.patch("builtins.print"):
            CLI_MODULE.main()
        probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
