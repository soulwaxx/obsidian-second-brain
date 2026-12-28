"""Idea opportunities and proposal checks on frozen synthetic fixtures; reports only, never a quality gate."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import review_ideas

FIXTURE = ROOT / "tests/fixtures/review-ideas"
PAGES = ROOT / "tests/fixtures/review-volume/pages.json"
PARTS = {"development": {"tidewren", "papercairn"}, "heldout": {"copperloom", "mossbell"}}
# Development only unless asked: the held-out cases must not guide changes to the implementation.
SELECTED = ["development"]


def write(vault, pages):
    for path, text in pages.items():
        (vault / path).parent.mkdir(parents=True, exist_ok=True)
        (vault / path).write_text(text, encoding="utf-8")


class ReviewIdeasExperimentTests(unittest.TestCase):
    def test_opportunities(self):
        """Precision and size on review-volume pages; a group counts for a part only if all its pages do."""
        pages = json.loads(PAGES.read_text(encoding="utf-8"))
        projects = {path: yaml.safe_load(text.split("---", 2)[1]).get("project") for path, text in pages.items()}
        with tempfile.TemporaryDirectory() as tmp:
            write(Path(tmp), pages)
            result = review_ideas.opportunities(Path(tmp))
        groups = [tuple(ref["page"] for ref in item["premises"]) for item in result["items"]]
        report = {"pages": len(pages), "groupsAllProjects": len(groups),
                  "groupSizes": dict(sorted(Counter(map(len, groups)).items())),
                  "abstentions": len(result["abstentions"]), "parts": {}}
        for part in SELECTED:
            path = FIXTURE / f"opportunities-{'dev' if part == 'development' else part}.json"
            labels = ({tuple(sorted(row["pages"])): row["label"] for row in json.loads(path.read_text())}
                      if path.exists() else {})
            selected = [group for group in groups if all(projects[page] in PARTS[part] for page in group)]
            found = Counter(labels.get(group, "unlabeled") for group in selected)
            judged = found["useful"] + found["not-useful"]
            report["parts"][part] = {"groups": len(selected), "labels": dict(sorted(found.items())),
                                     "precision": round(found["useful"] / judged, 3) if judged else None}
        print(json.dumps(report, indent=1))

    def test_checks(self):
        """Refusals of unsound proposals, false alarms on sound ones and dropped-wording notes."""
        data = json.loads((FIXTURE / "proposals.json").read_text(encoding="utf-8"))
        for part in SELECTED:
            categories, rows = {}, []
            for case in data[part]["cases"]:
                with tempfile.TemporaryDirectory() as tmp:
                    vault = Path(tmp)
                    write(vault, data[part]["pages"])
                    statements = []
                    for statement in case["statements"]:
                        premises = []
                        for premise in statement["premises"]:
                            text = data[part]["pages"][premise["page"]]
                            premises.append({"quote": premise["quote"], "readRef": {
                                "page": premise["page"], "expectedHash": hashlib.sha256(text.encode()).hexdigest(),
                                "start": 0, "end": len(text), "view": "current"}})
                        statements.append({"text": statement["text"], "premises": premises})
                    for page, text in case.get("changes", {}).items():
                        if text is None:
                            (vault / page).unlink()
                        else:
                            write(vault, {page: text})
                    result = review_ideas.evaluate(vault, review_ideas.parse(
                        {"kind": case["kind"], "title": case["title"], "statements": statements}))
                problems = sorted({p for row in [result, *result["statements"]] for p in row.get("problems", [])})
                dropped = {key: sorted({value for row in result["statements"]
                                        for value in row.get("dropped", {}).get(key, [])})
                           for key in ("numbers", "qualifiers")}
                refused = result["status"] != "checkable"
                row = categories.setdefault(case["category"], Counter())
                row.update(cases=1, unsound=int(not case["sound"]), refused=int(refused),
                           unsoundRefused=int(refused and not case["sound"]), soundRefused=int(refused and case["sound"]),
                           droppedNumberNote=int(bool(dropped["numbers"])), droppedQualifierNote=int(bool(dropped["qualifiers"])))
                rows.append({"name": case["name"], "sound": case["sound"], "status": result["status"],
                             "problems": problems, "dropped": dropped})
            total = sum(categories.values(), Counter())
            print(json.dumps({"part": part, "total": total, "categories": categories, "cases": rows}, indent=1))


def synthetic(vault, words_per_page):
    """1,000 linked pages in 20 projects, generated from a fixed seed."""
    rng = random.Random(145)
    size = 400 if words_per_page < 100 else 20000
    words = set()
    while len(words) < size:
        words.add("".join(rng.choice("bcdfgklmnprst") + rng.choice("aeiou") for _ in range(rng.choice((3, 4)))))
    words = sorted(words)
    # Each page also draws on one of 300 small topics, so that some pages share specific wording.
    topics = [[f"topic{number}{rng.choice('bcdfg')}{index}" for index in range(12)] for number in range(300)]
    pages = {}
    for number in range(1000):
        project, page = divmod(number, 50)
        links = range(1, 50) if page == 0 else rng.sample(range(50), 3)
        pages[f"wiki/p{project:02}/page-{page:02}.md"] = (
            f"---\ntype: {'project' if page == 0 else 'concept'}\n---\n# Page {number}\n"
            + " ".join(rng.choices(words, k=words_per_page) + rng.sample(topics[number % 300], 9)) + "\n\n"
            + "".join(f"- [link](page-{target:02}.md)\n" for target in links))
    write(vault, pages)
    return pages


def measure(command, env):
    """Median wall time and peak memory of five runs after one that warms the file cache."""
    times, peaks = [], []
    for _ in range(6):
        with tempfile.TemporaryFile() as out:
            started = time.perf_counter()
            child = subprocess.Popen(command, env=env, stdout=out)
            _, status, usage = os.wait4(child.pid, 0)
            times.append(time.perf_counter() - started)
            child.returncode = os.waitstatus_to_exitcode(status)
            size = out.seek(0, 2)
            out.seek(0)
            if child.returncode:
                raise RuntimeError(out.read().decode())
            peaks.append(usage.ru_maxrss / (1048576 if sys.platform == "darwin" else 1024))
    return {"seconds": round(statistics.median(times[1:]), 3),
            "peakMiB": round(statistics.median(peaks[1:]), 1), "outputBytes": size}


def benchmark():
    for name, words_per_page in (("short pages", 25), ("long pages", 900)):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            pages = synthetic(vault, words_per_page)
            env = dict(os.environ, HOME=tmp, OBSIDIAN_AGENT_CONFIG=tmp + "/none.json", PYTHONDONTWRITEBYTECODE="1")
            env.pop("OBSIDIAN_VAULT_PATH", None)
            report = {"vault": name, "bytes": sum(map(len, pages.values()))}
            command = [sys.executable, str(ROOT / "scripts/obsidian-second-brain.py"), "review"]
            tail = ["--vault", str(vault), "--json"]
            report["review scan"] = measure([*command, "scan", *tail], env)
            report["ideas scan"] = measure([*command, "ideas", "scan", *tail], env)
            for count in (2, 16):
                statements = []
                for path in list(pages)[1:count + 1]:
                    text = pages[path]
                    body = text.split("\n", 4)[4].split("\n")[0]
                    statements.append({"text": "A statement.", "premises": [{"quote": body[:60].rsplit(" ", 1)[0], "readRef": {
                        "page": path, "expectedHash": hashlib.sha256(text.encode()).hexdigest(),
                        "start": 0, "end": len(text), "view": "current"}}]})
                if count == 2:
                    statements = [{"text": "A statement.",
                                   "premises": [p for row in statements for p in row["premises"]]}]
                proposal = Path(tmp) / "proposal.json"
                proposal.write_text(json.dumps({"kind": "idea", "title": "Benchmark", "statements": statements}))
                report[f"ideas check, {count} premise pages"] = measure(
                    [*command, "ideas", "check", "--proposal", str(proposal), *tail], env)
            print(json.dumps(report, indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parts", nargs="+", choices=PARTS, default=SELECTED)
    parser.add_argument("--bench", action="store_true", help="only time the commands on 1,000-page vaults")
    options, remaining = parser.parse_known_args()
    if options.bench:
        benchmark()
        sys.exit(0)
    SELECTED = options.parts
    unittest.main(argv=sys.argv[:1] + remaining)
