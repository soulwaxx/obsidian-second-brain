#!/usr/bin/env python3
"""The unshipped dashboard prototype. ``--measure`` compares it with the CLI reports on 1,000 synthetic pages."""
import contextlib
from datetime import datetime, timezone
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "experiments/dashboard"))
import dashboard

PROTOTYPE = ROOT / "experiments/dashboard/dashboard.py"
CLI = ROOT / "scripts/obsidian-second-brain.py"
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
# Three dated headings make one consolidation warning per page.
UPDATES = "".join(f"\n## Update 2020-01-0{day}\n\nEntry.\n" for day in (1, 2, 3))
TAGS = {"html", "head", "meta", "title", "body", "h1", "h2", "p", "table", "tr", "th", "td", "bdi"}
ATTRIBUTES = {"lang", "charset", "http-equiv", "content", "border"}
CSP = "default-src 'none'; base-uri 'none'; form-action 'none'"


class Parsed(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags, self.attributes, self.metas, self.cells = set(), [], [], []
        self.cell = False
        self.feed(source)

    def handle_starttag(self, tag, attributes):
        self.tags.add(tag)
        self.attributes += attributes
        if tag == "meta":
            self.metas.append(dict(attributes))
        if tag == "td":
            self.cell = True
            self.cells.append("")

    def handle_endtag(self, tag):
        if tag == "td":
            self.cell = False

    def handle_data(self, data):
        if self.cell:
            self.cells[-1] += data


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.vault = self.root / "vault"
        (self.vault / "wiki").mkdir(parents=True)
        self.output = self.root / "report.html"
        environment = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                       "OBSIDIAN_AGENT_CONFIG": str(self.root / "no-config.json"),
                       "PYTHONDONTWRITEBYTECODE": "1"}
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("OBSIDIAN_VAULT_PATH", None)

    def write(self, path, body=UPDATES, *, policy=None, meta="type: concept"):
        target = self.vault / path
        target.parent.mkdir(parents=True, exist_ok=True)
        line = f"x-osb-retrieval: {policy}\n" if policy else ""
        target.write_text(f"---\n{meta}\n{line}---\n{body}\n", encoding="utf-8")

    def generate(self, output=None):
        output = output or self.output
        dashboard.generate(self.vault, output, now=NOW)
        return output.read_text(encoding="utf-8")

    def assert_static(self, source):
        parsed = Parsed(source)
        self.assertLessEqual(parsed.tags, TAGS)
        self.assertLessEqual({name for name, _ in parsed.attributes}, ATTRIBUTES)
        self.assertIn({"http-equiv": "Content-Security-Policy", "content": CSP}, parsed.metas)
        return parsed


class DashboardTests(Base):
    def test_snapshot_of_both_reports(self):
        self.write("wiki/b.md")
        self.write("wiki/a.md")
        self.write("wiki/note.md", "Text.",
                   meta="type: synthesis\nx-evidence-dependencies:\n  - page: wiki/a.md\n    hash: '" + "0" * 64 + "'")
        source = self.generate()
        cells = self.assert_static(source).cells
        self.assertEqual([cell for cell in cells if cell in ("wiki/a.md", "wiki/b.md")],
                         ["wiki/a.md", "wiki/b.md", "wiki/a.md"])  # two findings, then the changed premise
        self.assertIn("changed", cells)
        self.assertIn("Generated 2026-01-02 03:04:05 UTC. This is a snapshot, not live.", source)
        self.assertNotIn("0" * 64, source)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(source, self.generate(self.root / "again.html"))

    def test_hostile_names_titles_and_statuses(self):
        names = ['wiki/"><img src=x onerror=alert(1)>.md', "wiki/javascript:alert(1).md",
                 "wiki/a\u202egnp.md", "wiki/' onmouseover='x.md", "wiki/&amp;<script>.md"]
        for name in names:
            self.write(name, meta='type: concept\ntitle: "<script>title()</script>"')
        self.write("wiki/note.md", "Text.", meta=(
            'type: synthesis\nstatus: "<script src=//evil.example></script>\\u0007\\u2066"\n'
            "x-evidence-dependencies:\n  - page: 'wiki/<svg onload=x>.md'"))
        source = self.generate()
        parsed = self.assert_static(source)
        for name in names:
            self.assertIn(name.replace("\u202e", "[U+202E]"), parsed.cells)
        self.assertIn("<script src=//evil.example></script>[U+0007][U+2066]", parsed.cells)
        self.assertIn("wiki/<svg onload=x>.md", parsed.cells)
        self.assertNotIn("title()", source)
        for raw in ("<script", "<img", "<svg", "\u202e", "\u2066", "\x07"):
            self.assertNotIn(raw, source)

    def test_hostile_finding_fields(self):
        hostile = "<a href='javascript:x'>\"go\"</a><script>s()</script>\x00\x1b\u200f\ud800\nhttp://evil.example"
        data = {"findings": [dict.fromkeys(("page", "severity", "type", "code", "message"), hostile)], "total": 2,
                "premises": {"truncated": True, "items": [
                    {"page": hostile, "status": hostile, "reasons": [{"source": hostile, "states": [hostile]}]}]}}
        source = dashboard.render(data, hostile)
        parsed = self.assert_static(source)  # no <a>, <script>, href or src
        source.encode("utf-8")
        self.assertNotIn('"go"', source)  # quotes are escaped too
        self.assertNotIn("'javascript:", source)
        self.assertEqual(len(parsed.cells), 9)
        for cell in parsed.cells:
            self.assertIn("<a href='javascript:x'>\"go\"</a>", cell)
            self.assertIn("[U+0000][U+001B][U+200F][U+D800][U+000A]", cell)
        self.assertIn("Showing 1 of 2 findings. The rest are left out", source)
        self.assertIn("The list was cut at its limit", source)

    def test_retrieval_policy_on_findings_and_premises(self):
        hashed = "\n    hash: '" + "0" * 64 + "'"
        values = {"plain": None, "norecall": "no-recall", "nosearch": "no-search",
                  "withdrawn": "withdrawn", "typo": "no-serach"}
        for name, value in values.items():
            self.write(f"wiki/zz{name}.md", policy=value)
            # Declaring pages with the same policy, and one visible page that depends on each target.
            self.write(f"wiki/yy{name}.md", policy=value,
                       meta=f"type: synthesis\nx-evidence-dependencies:\n  - page: wiki/absent-{name}.md")
        self.write("wiki/note.md", "Text.", meta="type: synthesis\nx-evidence-dependencies:\n" + "\n".join(
            f"  - page: wiki/zz{name}.md" + hashed for name in values))
        source = self.generate()
        for name in ("plain", "norecall"):
            self.assertIn(f"wiki/zz{name}.md", source)
            self.assertIn(f"wiki/yy{name}.md", source)
        for name in ("nosearch", "withdrawn", "typo"):
            self.assertNotIn(f"zz{name}", source)
            self.assertNotIn(f"yy{name}", source)
            self.assertNotIn(f"absent-{name}", source)
        self.assertIn("(a page excluded from retrieval)", source)

    def test_policy_change_needs_regeneration(self):
        self.write("wiki/kept.md")
        self.write("wiki/later.md")
        old = self.generate()
        for value in ("no-search", "withdrawn", "nonsense"):
            self.write("wiki/later.md", policy=value)
            new = self.generate(self.root / f"{value}.html")
            self.assertIn("wiki/kept.md", new)
            self.assertNotIn("wiki/later.md", new)
        # A written file is never updated: the old one still names the page.
        self.assertEqual(self.output.read_text(encoding="utf-8"), old)
        self.assertIn("wiki/later.md", old)

    def test_policy_change_during_generation_refuses(self):
        real = dashboard._cli
        for index, step in enumerate(("maintenance", "evidence")):
            with self.subTest(after=step):
                self.write("wiki/later.md")

                def change(*args, step=step):
                    result = real(*args)
                    if args[0] == step:
                        self.write("wiki/later.md", policy="withdrawn")
                    return result

                output = self.root / f"{index}.html"
                with mock.patch.object(dashboard, "_cli", change), \
                        self.assertRaisesRegex(ValueError, "maintenance report refused: stale continuation"):
                    dashboard.generate(self.vault, output)
                self.assertFalse(output.exists())

    def test_pagination_and_cap(self):
        for number in range(205):
            self.write(f"wiki/p{number:03}.md")
        source = self.generate()
        self.assertIn("Showing 205 of 205 findings.", source)
        self.assertIn("wiki/p204.md", source)
        with mock.patch.object(dashboard, "MAX_FINDINGS", 100):
            source = self.generate(self.root / "capped.html")
        self.assertIn("Showing 100 of 205 findings. The rest are left out", source)
        self.assertNotIn("wiki/p100.md", source)

    def test_refused_outputs(self):
        self.write("wiki/a.md")
        (self.root / "link").symlink_to(self.vault / "wiki")
        existing = self.root / "existing.html"
        existing.write_text("mine")
        (self.root / "dangling.html").symlink_to(self.root / "target.html")
        cases = {self.vault / "report.html": "outside the vault", self.vault / "wiki/r.html": "outside the vault",
                 self.root / "link/r.html": "outside the vault", existing: "already exists",
                 self.root / "dangling.html": "already exists", Path("relative.html"): "absolute",
                 self.root / "missing/r.html": "does not exist"}
        if (self.root / "VAULT").exists():  # case-insensitive filesystem
            cases[self.root / "VAULT/r.html"] = "outside the vault"
        for output, message in cases.items():
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, message):
                dashboard.generate(self.vault, output)
        self.assertEqual(existing.read_text(), "mine")
        self.assertFalse((self.root / "target.html").exists())
        self.assertEqual(sorted(p.name for p in self.vault.rglob("*")), ["a.md", "wiki"])

    def test_refused_report_writes_nothing(self):
        self.write("wiki/a.md", meta="type: synthesis\nx-evidence-dependencies: nonsense")
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = dashboard.main(["--vault", str(self.vault), "--output", str(self.output), "--json"])
        self.assertEqual(code, 1)
        self.assertIn("evidence report refused", json.loads(stream.getvalue())["error"])
        self.assertFalse(self.output.exists())

    def test_no_socket_in_generator_or_reports(self):
        self.write("wiki/a.md")
        hooks = self.root / "hooks"
        hooks.mkdir()
        # Loaded by the prototype and by every report subprocess; any socket use raises.
        (hooks / "sitecustomize.py").write_text(
            "import sys\n"
            "def hook(event, args):\n"
            "    if event.startswith('socket.'):\n"
            "        raise RuntimeError('socket used: ' + event)\n"
            "sys.addaudithook(hook)\n")
        environment = {**os.environ, "PYTHONPATH": str(hooks)}
        control = subprocess.run([sys.executable, "-c", "import socket; socket.socket()"], env=environment,
                                 capture_output=True, text=True)
        self.assertIn("socket used", control.stderr)
        result = subprocess.run([sys.executable, str(PROTOTYPE), "--vault", str(self.vault),
                                 "--output", str(self.output), "--json"], env=environment,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("wiki/a.md", self.assert_static(self.output.read_text()).cells)


def measure(pages=1000, runs=5):
    """Time and size on a synthetic vault; prints JSON and gates nothing."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        environment = {**os.environ, "HOME": str(root), "OBSIDIAN_AGENT_CONFIG": str(root / "no-config.json")}
        os.environ.update(environment)

        def cli(*args):
            return subprocess.run([sys.executable, "-B", str(CLI), *args], env=environment, check=True,
                                  capture_output=True).stdout

        def median(action):
            times = []
            for _ in range(runs):
                started = time.perf_counter()
                action()
                times.append(time.perf_counter() - started)
            return round(statistics.median(times), 3)

        results = {"python": platform.python_version(), "platform": platform.platform(), "pages": pages, "runs": runs}
        for findings in (100, 1000):
            vault = root / f"vault{findings}"
            (vault / "wiki").mkdir(parents=True)
            for number in range(pages):
                body = UPDATES if number < findings else "\nA short note about one subject.\n"
                (vault / f"wiki/page-{number:04}.md").write_text(f"---\ntype: concept\n---\n# Page {number}\n{body}")
            first = ["maintenance", "--vault", str(vault), "--limit", "100"]

            def all_findings():
                page = json.loads(cli(*first, "--json"))
                while page["continuation"]:
                    page = json.loads(cli(*first, "--json", "--offset", str(page["continuation"]["offset"]),
                                          "--expected-snapshot", page["snapshot"]))

            output = root / "report.html"

            def build():
                output.unlink(missing_ok=True)
                dashboard.generate(vault, output)

            results[f"findings{findings}"] = {
                "cliFirstPageSeconds": median(lambda: cli(*first)),
                "cliAllPagesSeconds": median(all_findings),
                "premisesSeconds": median(lambda: cli("evidence", "premises", "--vault", str(vault), "--json")),
                "dashboardSeconds": median(build),
                "cliFirstPageBytes": len(cli(*first)),
                "htmlBytes": output.stat().st_size,
            }
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] == ["--measure"]:
        measure()
    else:
        unittest.main()
