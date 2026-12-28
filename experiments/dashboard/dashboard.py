#!/usr/bin/env python3
"""Unshipped prototype: one static HTML snapshot of the maintenance and premise reports."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import subprocess
import sys
import unicodedata

CLI = Path(__file__).resolve().parents[2] / "scripts/obsidian-second-brain.py"
MAX_FINDINGS = 1000
MAX_PREMISE_PAGES = 100
TIMEOUT = 120
EXCLUDED = {"no-search", "withdrawn"}


def _cli(*args):
    result = subprocess.run([sys.executable, "-B", str(CLI), *args, "--json"], capture_output=True, timeout=TIMEOUT)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = None
    if result.returncode or not isinstance(data, dict):
        detail = data.get("error") if isinstance(data, dict) else result.stderr.decode("utf-8", "replace").strip()[-500:]
        raise ValueError(f"{args[0]} report refused: {detail}")
    return data


def collect(vault):
    """Run the CLI reports, which apply the retrieval policy to the live pages."""
    report = ["maintenance", "--vault", str(vault)]
    page = _cli(*report, "--limit", "100")
    snapshot, total, findings = page["snapshot"], page["total"], page["findings"]
    while page["continuation"] and len(findings) < MAX_FINDINGS:
        page = _cli(*report, "--limit", "100", "--offset", str(page["continuation"]["offset"]),
                    "--expected-snapshot", snapshot)
        findings += page["findings"]
    premises = _cli("evidence", "premises", "--vault", str(vault), "--limit", str(MAX_PREMISE_PAGES))
    # The maintenance snapshot binds every page's bytes, so this refuses a policy change made since the first call.
    _cli(*report, "--limit", "1", "--expected-snapshot", snapshot)
    return {"findings": findings, "total": total, "premises": premises}


def text(value):
    """Escape for HTML; show control, bidirectional and other invisible characters as their code point."""
    shown = "".join(f"[U+{ord(c):04X}]" if unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else c
                    for c in str(value))
    return html.escape(shown, quote=True)


def _table(headings, rows):
    if not rows:
        return "<p>None.</p>"
    lines = ['<table border="1">', "<tr>" + "".join(f"<th>{text(h)}</th>" for h in headings) + "</tr>"]
    # <bdi> keeps right-to-left names from reordering the neighbouring cells.
    lines += ["<tr>" + "".join(f"<td><bdi>{text(cell)}</bdi></td>" for cell in row) + "</tr>" for row in rows]
    return "\n".join(lines + ["</table>"])


def _premise_name(reason):
    if EXCLUDED & set(reason["states"]):
        return "(a page excluded from retrieval)"  # never its path or ID
    return reason["source"] if "source" in reason else reason["page"]


def render(data, generated):
    # Both reports are already in a deterministic order.
    findings = [[f["page"], f["severity"], f["type"], f["code"], f["message"]] for f in data["findings"]]
    premises = data["premises"]
    reviews = [[item["page"], item["status"] or "", _premise_name(reason), ", ".join(reason["states"])]
               for item in premises["items"] for reason in item["reasons"]]
    shown = f"Showing {len(findings)} of {data['total']} findings."
    if len(findings) < data["total"]:
        shown += " The rest are left out; use the maintenance command to read them."
    return "\n".join([
        "<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; base-uri \'none\'; form-action \'none\'">',
        "<title>Wiki maintenance snapshot</title>", "</head>", "<body>",
        "<h1>Wiki maintenance snapshot</h1>",
        f"<p>Generated {text(generated)}. This is a snapshot, not live. Later edits and changes to "
        "page retrieval policies do not reach this file. Delete it and generate a new one.</p>",
        "<p>Findings and review candidates are advisory.</p>",
        "<h2>Maintenance findings</h2>", f"<p>{text(shown)}</p>",
        _table(("Page", "Severity", "Type", "Code", "Message"), findings),
        "<h2>Declared premises to review</h2>",
        "<p>The list was cut at its limit; more pages need review.</p>" if premises["truncated"] else "",
        _table(("Page", "Status", "Premise", "State"), reviews),
        "</body>", "</html>", ""])


def _destination(output, vault):
    """The resolved output path: absolute, new, and outside the vault."""
    output = Path(output)
    if not output.is_absolute():
        raise ValueError("--output must be an absolute path")
    parent = Path(os.path.realpath(output.parent))
    if not parent.is_dir():
        raise ValueError("output directory does not exist")
    # Compare identities, not strings: a filesystem can ignore case or Unicode normalization.
    inside = [os.stat(p) for p in (vault, vault / "wiki") if p.exists()]
    if any(os.path.samestat(os.stat(ancestor), root) for ancestor in (parent, *parent.parents) for root in inside):
        raise ValueError("output must be outside the vault")
    if os.path.lexists(parent / output.name):
        raise ValueError("output already exists")
    return parent / output.name


def generate(vault, output, *, now=None):
    vault = Path(os.path.realpath(vault))
    if not vault.is_dir():
        raise ValueError("vault is not a directory")
    target = _destination(output, vault)
    data = collect(vault)
    generated = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S UTC")
    content = render(data, generated).encode("utf-8")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    return {"written": str(target), "bytes": len(content), "findings": len(data["findings"]),
            "totalFindings": data["total"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--output", required=True, help="new absolute .html path outside the vault")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = generate(args.vault, args.output)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"dashboard: {exc}",
              file=sys.stdout if args.json else sys.stderr)
        return 1
    print(json.dumps(result) if args.json else
          f"Wrote {result['written']} ({result['bytes']} bytes, {result['findings']} of "
          f"{result['totalFindings']} findings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
