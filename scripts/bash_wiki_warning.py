#!/usr/bin/env python3
"""Non-blocking warning for shell commands that write under the selected wiki/.

Shell parsing cannot be reliable, so this is a heuristic that only ever warns:
the bash command text arrives on stdin and standard output is either empty or
one warning for the agent. It reads no vault files and never blocks. Writes
made by python/node/other programs are not recognised here; the agent-end
detection in wiki_lifecycle.py catches changed pages whatever wrote them.
"""
from __future__ import annotations

import argparse
import os
import re
import sys

COMMAND_START = r"(?:^|[;&|(`{\n]|\$\(|\b(?:sudo|xargs|exec|nohup|time|do|then|else)\s)\s*(?:\w+=\S*\s+)*(?:\S*/)?"
WRITE_PATTERNS = (
    re.compile(COMMAND_START + r"(?:tee|mv|cp|rm|rmdir|touch|install|ln|truncate|rsync|dd|unlink|shred)(?![\w./-])", re.MULTILINE),
    re.compile(r"\b(?:sed|perl)\b[^|;&\n]*\s(?:-[A-Za-z]*i[A-Za-z]*|--in-place)(?![\w-])"),
    re.compile(r"\bfind\b[^|;&\n]*\s-delete\b"),
    # A redirection to a file; "->" and "=>" are usually text, not shell.
    re.compile(r"(?<![-=])>"),
)
# Descriptor duplication and the null device are not file writes.
HARMLESS_REDIRECTS = re.compile(r"(?:\d*>&\d+-?|&?\d*>>?\s*/dev/null)")
MESSAGE = (
    "Obsidian wiki: this bash command appears to write under the selected wiki/ ({wiki}). "
    "Shell writes bypass the write guard, the secret check and lifecycle capture. "
    "Use the write or edit tool for wiki pages (wiki/index.md and wiki/log.md are generated; never write them). "
    "The command was not blocked; pages changed this way are detected at the end of the agent run and "
    "finalized, but a secret found then can only be reported, not refused."
)


def writes(command: str) -> bool:
    command = HARMLESS_REDIRECTS.sub(" ", command)
    return any(pattern.search(command) for pattern in WRITE_PATTERNS)


def names_wiki(command: str, cwd: str, roots: list[str]) -> bool:
    home = os.path.expanduser("~")
    command = re.sub(r"(?<![\w/])(?:~|\$HOME|\$\{HOME\})(?=/)", home, command)
    if any(re.search(re.escape(root) + r"/wiki(?![\w.-])", command, re.IGNORECASE) for root in roots):
        return True
    # Another spelling of the same directory (symlink, "..", /var vs /private/var).
    wiki = os.path.realpath(roots[0]) + "/wiki"
    for token in re.findall(r"/[^\s\"'`;&|<>()=]*wiki(?![\w.-])(?:/[^\s\"'`;&|<>()=]*)?", command, re.IGNORECASE):
        real = os.path.realpath(token)
        if real == wiki or real.startswith(wiki + "/"):
            return True
    relative = re.search(r"""(?:^|[\s"'=(:<>])(?:\./)?wiki/""", command, re.IGNORECASE)
    if not relative:
        return False
    inside = any(os.path.realpath(cwd) == root or os.path.realpath(cwd).startswith(root + os.sep) for root in roots)
    return inside or any(root in command for root in roots)


def warning(command: str, cwd: str, vault: str, alias: str | None) -> str | None:
    roots = list(dict.fromkeys(root.rstrip("/") for root in (os.path.realpath(vault), vault, alias) if root))
    if names_wiki(command, cwd, roots) and writes(command):
        return MESSAGE.format(wiki=f"{roots[0]}/wiki")
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", required=True)
    parser.add_argument("--vault-alias", help="the vault path as configured, when it differs from the resolved one")
    parser.add_argument("--cwd", required=True)
    args = parser.parse_args()
    try:
        message = warning(sys.stdin.read(), args.cwd, args.vault, args.vault_alias)
    except (OSError, UnicodeError, re.error):
        return 0
    if message:
        print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
