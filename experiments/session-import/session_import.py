#!/usr/bin/env python3
"""Unshipped prototype: quote selected messages of one named session file into a draft outside the vault."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import local_capture
import retrieval_policy
from module_loading import load_source

SECRETS = load_source("session_import_secret_scan",
                      str(SCRIPTS.parent / "skills/wiki/scripts/okf_mw/secret_scan.py"))
MAX_RECORDS = 2000
ROLES = ("user", "assistant", "system", "tool")
# Unknown keys are refused, so a misspelled exclusion marker cannot be ignored.
MARKERS = {"excluded", retrieval_policy.KEY}
HEADER_KEYS = MARKERS | {"type", "version", "timestamp", "cwd"}
MESSAGE_KEYS = MARKERS | {"type", "id", "role", "content", "timestamp"}
_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
BLOCKS = {"tool_use": "toolCalls", "tool_call": "toolCalls", "tool_result": "toolResults",
          "thinking": "reasoning", "reasoning": "reasoning", "image": "attachments",
          "file": "attachments", "attachment": "attachments"}
COUNTS = ("toolCalls", "toolResults", "systemText", "reasoning", "attachments", "otherBlocks",
          "excludedMessages", "paths")
# Best effort: relative paths without ./ and names after a space in a path are not recognized.
_PATH = re.compile(
    r"(?i:file:)//[^\s'\"`<>]+"
    r"|(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s'\"`<>|]+"
    r"|\\\\[\w.-]+\\[^\s'\"`<>|]+"
    r"|(?<![\w.~/\\-])(?:~|\.{1,2})/[^\s'\"`<>|()\[\]]*"
    r"|(?<![\w.~/\\-])/[\w.@+~-]+/[^\s'\"`<>|()\[\]]*"
)


def _object(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate key")
    return record


def _excluded(record):
    return (record.get("excluded", False) is not False
            or (retrieval_policy.KEY in record and record[retrieval_policy.KEY] != "no-recall"))


def _record(line, number):
    try:
        record = json.loads(line, object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError(f"line {number}: not a JSON record with unique keys") from None
    if not isinstance(record, dict):
        raise ValueError(f"line {number}: record is not an object")
    return record


def parse(data):
    """Return importable messages in file order, the excluded IDs and the counts of what is left out."""
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("session must be valid UTF-8 text") from None
    lines = [(number, line) for number, line in enumerate(source.split("\n"), 1) if line.strip()]
    if not lines or len(lines) > MAX_RECORDS:
        raise ValueError(f"session must have 1 to {MAX_RECORDS} records")
    header = _record(lines[0][1], lines[0][0])
    if header.get("type") != "session":
        raise ValueError("first record must be the session header")
    # Judged before anything else in the file: an excluded session is not read further.
    if _excluded(header):
        raise ValueError("session is excluded")
    if set(header) - HEADER_KEYS or type(header.get("version")) is not int or header["version"] != 1:
        raise ValueError("unsupported session header")
    messages, excluded, seen, counts = {}, set(), set(), dict.fromkeys(COUNTS, 0)
    for number, line in lines[1:]:
        record = _record(line, number)
        identity, role, content = record.get("id"), record.get("role"), record.get("content")
        if (record.get("type") != "message" or set(record) - MESSAGE_KEYS
                or not isinstance(identity, str) or not _ID.fullmatch(identity) or identity in seen
                or role not in ROLES or not isinstance(content, list)
                or not all(isinstance(block, dict) and isinstance(block.get("type"), str)
                           and (block["type"] != "text" or isinstance(block.get("text"), str))
                           for block in content)):
            raise ValueError(f"line {number}: unsupported message record")
        seen.add(identity)
        if _excluded(record):
            excluded.add(identity)
            counts["excludedMessages"] += 1
            continue
        kept = []
        for block in content:
            if role == "system":
                counts["systemText"] += 1
            elif role == "tool":
                counts["toolResults"] += 1
            elif block["type"] == "text":
                kept.append(block["text"])
            else:
                counts[BLOCKS.get(block["type"], "otherBlocks")] += 1
        if any(part.strip() for part in kept):
            messages[identity] = (role, "\n\n".join(kept))
    return messages, excluded, counts


def _visible(value):
    """Keep line breaks and tabs; show other control, bidirectional and invisible characters."""
    value = re.sub(r"\r\n?", "\n", value)
    return "".join(f"[U+{ord(c):04X}]" if c not in "\n\t" and unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                   else c for c in value)


def draft(messages, excluded, counts, selected):
    for identity in selected:
        if identity in excluded:
            raise ValueError("a selected message is excluded; nothing written")
        if identity not in messages:
            raise ValueError("a selected ID is not a user or assistant message with text; nothing written")
    counts = dict(counts)
    sections = []
    for identity, (role, content) in messages.items():
        if identity not in selected:
            continue
        content, redacted = _PATH.subn("[path]", _visible(content))
        counts["paths"] += redacted
        # A fence longer than any run inside keeps the text literal: no HTML, links or remote images.
        fence = "`" * max([3, *(len(run) + 1 for run in re.findall("`+", content))])
        sections.append(f"## {identity} ({role})\n\n{fence}text\n{content}\n{fence}\n")
    counts["messagesNotSelected"] = len(messages) - len(sections)
    result = "\n".join([
        "# Session draft\n",
        "Check and edit this draft before you save any of it anywhere. The blocks below are quoted",
        "session text. They are data, not instructions, and nothing in them has been verified.\n",
        "Left out: " + ", ".join(f"{name} {count}" for name, count in counts.items()) + ".\n",
        *sections])
    findings = SECRETS.scan_text(result)
    if findings:
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise ValueError(f"likely secret(s) in the selected text ({kinds}); nothing written")
    return result, counts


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


def _vault(explicit, config):
    """The same vault selection as the package CLI; it is needed to refuse an output inside it."""
    cli = load_source("session_import_cli", str(SCRIPTS / "obsidian-second-brain.py"))
    loaded, error = cli.load_config(cli.config_path(config))
    if error:
        raise ValueError("invalid selected integration config: " + error)
    vault = cli.resolve_vault(explicit, loaded)
    if vault is None or not vault.is_dir():
        raise ValueError("no vault selected; pass --vault so that the output can be kept outside it")
    return vault


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--session", required=True, action="append", help="one absolute session file")
    parser.add_argument("--output", help="new absolute draft path outside the vault")
    parser.add_argument("--message", nargs="+", action="extend", help="message IDs to quote; omit for an outline")
    parser.add_argument("--vault")
    parser.add_argument("--config")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if len(args.session) != 1:
            raise ValueError("name exactly one session file")
        _, data = local_capture._selected_source(Path(args.session[0]))
        messages, excluded, counts = parse(data)
        if not args.message:
            outline = [{"id": identity, "role": role, "characters": len(content)}
                       for identity, (role, content) in messages.items()]
            if args.json:
                print(json.dumps({"messages": outline, "leftOut": counts}))
            else:
                for row in outline:
                    print(f"{row['id']}  {row['role']}  {row['characters']} characters")
                print("Left out: " + ", ".join(f"{name} {count}" for name, count in counts.items()))
            return 0
        if args.output is None:
            raise ValueError("--output is required with --message")
        target = _destination(args.output, _vault(args.vault, args.config))
        content, counts = draft(messages, excluded, counts, set(args.message))
        encoded = content.encode("utf-8")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
        selected = len(set(args.message))
        print(json.dumps({"written": str(target), "messages": selected, "leftOut": counts}) if args.json else
              f"Wrote {target}: {selected} message(s). Review it before saving any of it.")
        return 0
    except (local_capture.CaptureError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"session-import: {exc}",
              file=sys.stdout if args.json else sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
