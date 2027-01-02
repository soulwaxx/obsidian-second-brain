"""Which Python interpreters can do this package's wiki work: connect, setup, doctor and the launchers ask here.

Run as a program it judges its own interpreter (exit 0 when it can), so it must stay importable by older Pythons.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

MIN_PYTHON = (3, 12)
MIN_PYTHON_TEXT = "%d.%d" % MIN_PYTHON


class Refusal(Exception):
    """A file or selection that cannot be changed safely; carries the manual snippet."""

    def __init__(self, code: str, message: str, path: Path | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.path = path
        self.snippet: str | None = None
        self.agent: str | None = None


def explicit_python() -> str:
    """The PYTHON the user set, else "": a launcher or the hook passes its own choice on and names it in OSB_CHOSEN_PYTHON."""
    value = os.environ.get("PYTHON", "")
    return value if value.strip() and value != os.environ.get("OSB_CHOSEN_PYTHON") else ""


def gap() -> str:
    """Why the running interpreter cannot validate pages, else ""."""
    if sys.version_info < MIN_PYTHON:
        return "is older than Python " + MIN_PYTHON_TEXT
    try:
        import yaml  # noqa: F401
    except ImportError:
        return "cannot import yaml (PyYAML)"
    return ""


PROBE_CODE = """import sys, importlib.util as u
try:
    import yaml
    has_yaml = 1
except Exception:
    has_yaml = 0
print(int(sys.version_info >= %r), has_yaml, int(u.find_spec('markdown_it') is not None))
""" % (MIN_PYTHON,)


def probe_flags(path: Path, timeout: int) -> tuple[bool, bool, bool]:
    """(Python version is new enough, yaml imports, markdown_it is installed) for an interpreter; read-only."""
    if path == Path(os.path.abspath(sys.executable)):
        try:
            import yaml  # noqa: F401
            has_yaml = True
        except ImportError:
            has_yaml = False
        return sys.version_info >= MIN_PYTHON, has_yaml, importlib.util.find_spec("markdown_it") is not None
    # Same process group on purpose: a cancelled doctor is killed by group. So on a timeout only ``path`` itself is
    # killed; what a hanging wrapper script started stays until it ends.
    result = subprocess.run([str(path), "-B", "-c", PROBE_CODE], capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    python_ok, yaml_ok, markdown_ok = (bool(int(value)) for value in result.stdout.split())
    return python_ok, yaml_ok, markdown_ok


def saved_problem(path: str) -> str:
    """Why the interpreter a config saves cannot do the wiki work, else "" (worded as gap() is)."""
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return "is missing or is not executable"
    try:
        python_ok, has_yaml, _ = probe_flags(Path(path), 5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "could not be run"
    if not python_ok:
        return "is older than Python " + MIN_PYTHON_TEXT
    return "" if has_yaml else "cannot import yaml (PyYAML)"


def probe_interpreter(selected: str | None) -> tuple[str, list[str]]:
    """Absolute interpreter path (symlinks kept, so venvs stay pinned) and advisory notes; refuses unusable ones."""
    path = Path(os.path.abspath(os.path.expanduser(selected or sys.executable)))
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Refusal("interpreter-invalid", f"interpreter {path} is not an executable file")
    try:
        python_ok, yaml_ok, markdown_ok = probe_flags(path, 30)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Refusal("interpreter-invalid", f"interpreter {path} could not be probed: {exc}") from exc
    if not python_ok:
        raise Refusal("interpreter-unsuitable", f"interpreter {path} is older than Python {MIN_PYTHON_TEXT}; select one with --python")
    if not yaml_ok:
        raise Refusal("interpreter-unsuitable", f"interpreter {path} cannot import yaml; install requirements.txt there or select another with --python")
    notes = [] if markdown_ok else [f"interpreter {path} lacks markdown-it-py; wiki_outline and wiki_read need requirements.txt installed there"]
    return str(path), notes


if __name__ == "__main__":
    problem = gap()
    if problem:
        print(problem)
    raise SystemExit(1 if problem else 0)
