#!/usr/bin/env python3
"""The package declares and emits OKF v0.3 (#100 e, #86 row A12).

A new bundle declares `okf_version: "0.3"`; an existing root frontmatter is never touched; the hook's session locator, the
D3 template in the skills and the MCP instructions agree; and everything the package itself authors validates under the
strict v0.3 rules. Every vault is a disposable synthetic fixture under a temporary HOME.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source  # noqa: E402

HOOK = ROOT / "hooks/obsidian-session.sh"
BOOTSTRAP = ROOT / "scripts/bootstrap-vault.py"
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"
CLI = ROOT / "scripts/obsidian-second-brain.py"
BATCH = load_source("okf_v03_emit_batch", str(ROOT / "scripts/wiki_batch.py"))
LEDGER = load_source("okf_v03_emit_ledger", str(ROOT / "scripts/evidence_ledger.py"))
LOCATOR_TEMPLATE = "Configured Obsidian wiki: <path> (OKF v0.3; writes are guarded and validated; sync is Obsidian Git-owned)."
PORTABLE = ("wiki", "wiki-query", "wiki-save", "wiki-ingest", "wiki-research", "wiki-health")
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def flat(text: str) -> str:
    return " ".join(text.split())


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / "home"
        self.vault = self.home / "vault"
        self.vault.mkdir(parents=True)
        self.config = self.home / ".config/obsidian-second-brain/properties.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"vaultPath": str(self.vault)}), encoding="utf-8")
        self.env = {**os.environ, "HOME": str(self.home), "OBSIDIAN_AGENT_CONFIG": str(self.config), **GIT_ENV}
        self.env.pop("OBSIDIAN_VAULT_PATH", None)

    def run_script(self, *argv, input=None):
        return subprocess.run([sys.executable, *map(str, argv)], env=self.env, input=input, text=True, capture_output=True)

    def scaffold(self):
        """The reviewed scaffold: preview, then apply with the previewed hash."""
        preview = self.run_script(BOOTSTRAP, "--vault", self.vault)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        applied = self.run_script(BOOTSTRAP, "--vault", self.vault, "--apply", "--confirm", json.loads(preview.stdout)["planHash"])
        self.assertEqual(applied.returncode, 0, applied.stderr)

    def validate(self, page: Path):
        result = self.run_script(MIDDLEWARE / "validate.py", page, "--wiki", self.vault / "wiki")
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return json.loads(result.stderr)

    def validate_wiki(self):
        """Every Markdown page under wiki/ (generated indexes and log.md included) validates under the declared version."""
        pages = sorted((self.vault / "wiki").rglob("*.md"))
        self.assertTrue(pages)
        for page in pages:
            report = self.validate(page)
            self.assertTrue(report["valid"] and not report["errors"], (page.relative_to(self.vault).as_posix(), report))

    def lint(self):
        return json.loads(self.run_script(MIDDLEWARE / "lint.py", self.vault, "--format", "json").stdout)

    def doctor(self):
        result = self.run_script(CLI, "doctor", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def batch(self, authority, *operations):
        bundle = {"version": 1, "operations": [{"path": path, "expectedHash": None, "content": content} for path, content in operations]}
        plan = BATCH.inspect(self.vault, bundle, self.config, authority)
        result = BATCH.apply(self.vault, bundle, self.config, plan["planHash"], authority)
        self.assertEqual(result["phase"], "complete")


class SessionLocatorTests(Fixture):
    """D3: the client class comes from the hook's locator; its text, the skills' template and the MCP instructions agree."""

    def start(self):
        result = subprocess.run(["bash", str(HOOK), "start", "--no-recall-notice"], cwd=self.home, env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def locator_lines(self, output):
        return [line for line in output.splitlines() if line.startswith("Configured Obsidian wiki:")]

    def test_the_hook_prints_one_v03_locator_whatever_version_the_bundle_declares(self):
        (self.vault / "wiki").mkdir()
        expected = f"Configured Obsidian wiki: {self.vault}/wiki (OKF v0.3; writes are guarded and validated; sync is Obsidian Git-owned)."
        # The locator names the format the package writes and validates (dual-read), not the declared bundle version.
        for declared in ('"0.3"', '"0.2"', None):
            index = self.vault / "wiki/index.md"
            index.unlink(missing_ok=True)
            if declared:
                index.write_text(f"---\nokf_version: {declared}\n---\n", encoding="utf-8")
            self.assertEqual(self.locator_lines(self.start()), [expected], declared)

    def test_the_template_in_every_portable_skill_copy_matches_the_hooks_line(self):
        (self.vault / "wiki").mkdir()
        line = self.locator_lines(self.start())[0]
        # The template is the hook's line with the path replaced; derive it from the hook output, not from the skills.
        self.assertEqual(line.replace(f"{self.vault}/wiki", "<path>"), LOCATOR_TEMPLATE)
        copy_root = self.home / ".agents/skills"  # where `connect codex` puts the plain copies Pi loads first
        for name in PORTABLE:
            (copy_root / name).mkdir(parents=True)
            shutil.copy(ROOT / "skills" / name / "SKILL.md", copy_root / name / "SKILL.md")
        shutil.copytree(ROOT / "skills/wiki/references", copy_root / "wiki/references")
        for name in ("wiki", "wiki/references/tool-surface.md"):
            path = copy_root / name if name.endswith(".md") else copy_root / name / "SKILL.md"
            text = flat(path.read_text(encoding="utf-8"))
            self.assertIn(flat(LOCATOR_TEMPLATE.rstrip(".")), text, path)
            self.assertNotIn("OKF v0.2; writes are guarded", text, path)
        # The classification rule the copies carry: keyed on the hook locator phrase, never on the MCP server's.
        classify = flat((copy_root / "wiki/references/tool-surface.md").read_text(encoding="utf-8"))
        self.assertIn("Classify the session by the hook session locator", classify)

    def test_no_skill_or_doc_quotes_a_v02_locator_and_mcp_text_never_carries_the_phrase(self):
        for path in [*(ROOT / "skills").rglob("*.md"), *(ROOT / "docs").glob("*.md"), ROOT / "README.md", ROOT / "AGENTS.md"]:
            self.assertNotIn("(OKF v0.2; writes are guarded", path.read_text(encoding="utf-8"), path)
        self.assertNotIn("guarded and validated", (ROOT / "scripts/obsidian-second-brain.mjs").read_text(encoding="utf-8"))
        self.assertIn("OKF v0.3; selected integration config", (ROOT / "scripts/obsidian-second-brain.mjs").read_text(encoding="utf-8"))


class EmitTests(Fixture):
    def test_a_scaffolded_bundle_declares_v03_and_validates_under_it(self):
        self.scaffold()
        index = (self.vault / "wiki/index.md").read_text(encoding="utf-8")
        self.assertTrue(index.startswith('---\nokf_version: "0.3"\n---\n'), index[:80])
        self.validate_wiki()
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["declared"], okf["ready"], okf["complete"], okf["nextActions"]), ("0.3", True, True, []))

    def test_an_existing_root_keeps_its_declared_version_byte_for_byte(self):
        self.scaffold()
        wiki = self.vault / "wiki"
        block = b'---\n# not yet upgraded\nokf_version: "0.2"\ntitle:   Old   # kept\n---\n'
        current = (wiki / "index.md").read_bytes()
        (wiki / "index.md").write_bytes(block + current[current.index(b"\n<!-- Generated"):])
        (self.vault / ".gitignore").write_text(".vault-meta/\n", encoding="utf-8")
        for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "owner vault"]):
            subprocess.run(["git", "-C", str(self.vault), *command], env=self.env, check=True, capture_output=True)
        (wiki / "page.md").write_text("---\ntype: note\n---\nBody\n", encoding="utf-8")
        synced = self.run_script(MIDDLEWARE / "sync.py", self.vault)
        self.assertEqual(synced.returncode, 0, synced.stdout + synced.stderr)
        self.assertTrue((wiki / "index.md").read_bytes().startswith(block))
        self.assertIn(b"page.md", (wiki / "index.md").read_bytes())
        # A reviewed batch (which finalizes through sync) leaves the declaration alone as well.
        self.batch("wiki-page", ("wiki/second.md", "---\ntype: note\n---\nBody\n"), *package_authored_pages()[1])
        self.assertTrue((wiki / "index.md").read_bytes().startswith(block))
        self.assertIn(b"second.md", (wiki / "index.md").read_bytes())
        self.validate_wiki()  # dual-read: the bundle still declares 0.2
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["declared"], okf["ready"]), ("0.2", True))
        self.assertEqual([action["argv"][-3:] for action in okf["nextActions"]], [["--plan", "--steps", "version"]])

    def test_package_authored_pages_validate_under_a_v03_bundle(self):
        self.scaffold()
        source, pages = package_authored_pages()
        self.batch("wiki-page", *pages)
        self.batch("wiki-ledger", (f"wiki/meta/evidence/{source['id']}.json", json.dumps(source, sort_keys=True)))
        self.validate_wiki()  # includes the generated indexes and the lifecycle's log.md
        self.assertTrue((self.vault / "wiki/log.md").is_file())
        report = self.lint()
        for key in ("dead_links", "provenance_errors", "status_out_of_vocabulary", "fallback_only_paths", "configuration_errors"):
            self.assertEqual(report[key], [], key)
        okf = self.doctor()["okfUpgrade"]
        self.assertEqual((okf["declared"], okf["ready"], okf["counts"], okf["nextActions"]),
                         ("0.3", True, {key: 0 for key in okf["counts"]}, []))

    def test_the_session_anchor_example_is_v03_valid(self):
        """A11 found it v0.2-only: a `sources` mapping without `resource`."""
        anchor = [block for block in reference_examples() if "example-session-turn-4" in block]
        self.assertEqual(len(anchor), 1)
        self.assertIn("resource: session:example-session/turn-4", anchor[0])


def package_authored_pages():
    """A ledger source record and the pages a skill tells an agent to write: the capture convention, a provenance and
    trust page, and every self-contained reference example. All use only shapes a v0.3 bundle accepts."""
    source = LEDGER.make_source("https://example.test/report", b"report bytes")
    capture = "0" * 63 + "1"
    pages = [
        # The capture convention: a dot-path outside the bundle, a scope descriptor that is never resolved.
        ("wiki/captured.md", "---\ntype: note\nsources:\n  - id: " + source["id"] + "\n    resource: .raw/agent-captures/" + capture
         + "\n---\n\n# Captured\n\nEvidence in the capture.\n"),
        ("wiki/topics/linked.md", "---\ntype: note\nsources:\n  - id: ledger\n    resource: ../captured.md\n    title: Captured\n"
         "generated: { by: agent/example, at: 2026-06-30T14:00:00Z }\nverified: { by: \"human:ana\", at: 2026-06-30T15:00:00Z }\n"
         "status: stable\n---\n\n# Linked\n"),
    ]
    # The reference examples a skill tells an agent to copy, all written as real pages.
    for number, block in enumerate(reference_examples()):
        pages.append((f"wiki/examples/example-{number}.md", "---\n" + block + "---\n\n# Example\n"))
    return source, pages


def reference_examples() -> list[str]:
    """Frontmatter YAML of every self-contained `type:` example in the shipped skills and references, placeholders excluded."""
    blocks = []
    for path in sorted([*(ROOT / "skills").rglob("*.md")]):
        for match in re.finditer(r"^```yaml\n(type:.*?)^```$", path.read_text(encoding="utf-8"), re.S | re.M):
            if "<" not in match.group(1):
                blocks.append(match.group(1))
    return blocks


class ExampleCoverageTests(unittest.TestCase):
    def test_the_reference_examples_are_found(self):
        blocks = reference_examples()
        self.assertGreaterEqual(len(blocks), 5)
        self.assertTrue(any("sources:" in block for block in blocks))


if __name__ == "__main__":
    unittest.main()
