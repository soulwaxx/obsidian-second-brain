#!/usr/bin/env python3
"""Non-blocking warning for shell commands that write under the selected wiki/.

Shell parsing cannot be reliable, so this is a heuristic that only ever warns:
the bash command text arrives on stdin and standard output is either empty or
one warning for the agent. It reads no vault files and never blocks. It looks
at the WRITE TARGET of simple commands (a redirect target, `tee`/`rm`/`touch`
arguments, `sed -i` files, a `cp`/`install`/`ln` destination, every `mv`
operand, `find -delete` paths, `dd of=`), following `cd` and simple `NAME=value`
assignments, so `cat wiki/a.md > /tmp/out` or `grep -r x wiki` do not warn.
Writes made by python/node/other programs, through `xargs`, or through
variables the command does not define are not recognised here; the run-end
detection in wiki_lifecycle.py catches changed pages whatever wrote them.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import sys

MESSAGE = (
    "Obsidian wiki: this bash command appears to write under the selected wiki/ ({wiki}). "
    "Shell writes bypass the write guard, the secret check and lifecycle capture. "
    "Use the write or edit tool for wiki pages (wiki/index.md and wiki/log.md are generated; never write them). "
    "The command was not blocked; pages changed this way are detected at the end of the agent run and "
    "finalized, but a secret found then can only be reported, not refused."
)
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
WRAPPERS = {"sudo", "doas", "time", "nohup", "exec", "command", "builtin", "env", "nice", "ionice", "stdbuf"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
EVERY_OPERAND = {"tee", "rm", "rmdir", "unlink", "shred", "truncate", "touch", "mv"}
DESTINATION = {"cp", "install", "ln", "rsync"}
MAX_DEPTH = 3


def lex(command: str) -> list[str]:
    lexer = shlex.shlex(command.replace("\\\n", " "), posix=True, punctuation_chars=";&|<>()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def strip_heredocs(command: str) -> str:
    """Drop heredoc bodies: they are data, not commands."""
    kept: list[str] = []
    terminator = None
    for line in command.split("\n"):
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        kept.append(line)
        opened = re.search(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][\w-]*)\1", line)
        if opened:
            terminator = opened.group(2)
    return "\n".join(kept)


def split_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token and set(token) <= set(";&|()\n"):
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def separate_redirects(segment: list[str]) -> tuple[list[str], list[str]]:
    """(command words, targets of output redirections)."""
    words: list[str] = []
    targets: list[str] = []
    skip = False
    for index, token in enumerate(segment):
        if skip:
            skip = False
            continue
        if token and set(token) <= set("<>&|") and ("<" in token or ">" in token):
            skip = True
            following = segment[index + 1] if index + 1 < len(segment) else ""
            if ">" in token and not re.fullmatch(r"\d+|-", following) and following:
                targets.append(following)
            if words and re.fullmatch(r"\d+", words[-1]):
                words.pop()  # the descriptor in `2>file`
            continue
        words.append(token)
    return words, targets


def operands(args: list[str]) -> list[str]:
    return [arg for arg in args if not arg.startswith("-") or arg == "-"]


def destination(args: list[str]) -> list[str]:
    for index, arg in enumerate(args):
        if arg == "-t" and index + 1 < len(args):
            return [args[index + 1]]
        if arg.startswith("--target-directory="):
            return [arg.partition("=")[2]]
    rest = operands(args)
    return rest[-1:]


class Scan:
    def __init__(self, wiki: str, cwd: str) -> None:
        self.wiki = wiki.casefold()
        self.cwd = cwd
        self.variables: dict[str, str] = {}
        self.home = os.path.expanduser("~")

    def expand(self, token: str) -> str:
        if token == "~" or token.startswith("~/"):
            token = self.home + token[1:]
        return re.sub(r"\$(?:\{(\w+)\}|(\w+))",
                      lambda m: self.variables.get(m.group(1) or m.group(2), os.environ.get(m.group(1) or m.group(2), m.group(0))), token)

    def resolve(self, token: str) -> str:
        return os.path.realpath(os.path.join(self.cwd, self.expand(token)))

    def in_wiki(self, token: str) -> bool:
        path = self.resolve(token).casefold()
        return path == self.wiki or path.startswith(self.wiki + os.sep)

    def writes(self, command: str, depth: int = 0) -> bool:
        try:
            tokens = lex(strip_heredocs(command))
        except ValueError:
            return False
        for segment in split_segments(tokens):
            words, targets = separate_redirects(segment)
            if any(self.in_wiki(target) for target in targets):
                return True
            while words and ASSIGNMENT.match(words[0]):
                name, _, value = words.pop(0).partition("=")
                self.variables[name] = self.expand(value)
            while words and os.path.basename(words[0].lstrip("\\")) in WRAPPERS:
                words.pop(0)
                while words and (words[0].startswith("-") or ASSIGNMENT.match(words[0])):
                    words.pop(0)
            if not words:
                continue
            name, args = os.path.basename(words[0].lstrip("\\")), words[1:]
            if name in {"cd", "pushd"}:
                rest = operands(args)
                if not rest:
                    self.cwd = self.home
                elif rest[0] != "-":
                    self.cwd = self.resolve(rest[0])
            elif name in SHELLS and depth < MAX_DEPTH:
                script = next((args[i + 1] for i, arg in enumerate(args[:-1]) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg)), None)
                if script is not None and self.writes(script, depth + 1):
                    return True
            elif name in EVERY_OPERAND:
                if any(self.in_wiki(arg) for arg in operands(args)):
                    return True
            elif name in DESTINATION:
                if any(self.in_wiki(arg) for arg in destination(args)):
                    return True
            elif name in {"sed", "perl", "ruby"}:
                if any(re.fullmatch(r"-[A-Za-z]*i[A-Za-z]*|--in-place(=.*)?", arg) for arg in args) \
                        and any(self.in_wiki(arg) for arg in operands(args)):
                    return True
            elif name == "dd":
                if any(arg.startswith("of=") and self.in_wiki(arg[3:]) for arg in args):
                    return True
            elif name == "find":
                if "-delete" in args or (("-exec" in args or "-execdir" in args) and any(os.path.basename(arg) in EVERY_OPERAND | DESTINATION for arg in args)):
                    leading = []
                    for arg in args:
                        if arg.startswith("-") or arg in {"!", "("}:
                            break
                        leading.append(arg)
                    if any(self.in_wiki(path) for path in leading):
                        return True
        return False


def warning(command: str, cwd: str, vault: str) -> str | None:
    if "wiki" not in command.casefold():
        return None
    wiki = os.path.join(os.path.realpath(vault), "wiki")
    return MESSAGE.format(wiki=wiki) if Scan(wiki, cwd).writes(command) else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", required=True)
    parser.add_argument("--cwd", required=True)
    args = parser.parse_args()
    try:
        message = warning(sys.stdin.read(), args.cwd, args.vault)
    except (OSError, UnicodeError, re.error, ValueError):
        return 0
    if message:
        print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
