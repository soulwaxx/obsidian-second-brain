"""Shared validation for the Obsidian agent integration config."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from semantic_profiles import setting_error as profile_setting_error

KNOWN_FLAGS = ("guard", "toc", "autoCommit", "retrievalRefresh")
PI_TOOL_EXPOSURES = ("direct", "codemode", "deferred")
# features.autoRecall is opt-in prompt-time recall. Hooks (jq), the Pi extension
# (TypeScript) and doctor all consume auto_recall_settings() through this module,
# so every reader interprets the value identically.
AUTO_RECALL_DEFAULTS = {"enabled": False, "maxResults": 3, "tokenBudget": 800, "hybrid": False}
AUTO_RECALL_BOUNDS = {"maxResults": (1, 5), "tokenBudget": (200, 2000)}
# features.semantic is the opt-in local embedding search (Ollama on a loopback endpoint). Its model, endpoint,
# timeouts, batching and prompt profile are read from here by every CLI, Pi, MCP, build and evaluation path
# (a per-call option wins); ``enabled`` makes search hybrid by default when the cached model verifies and
# ``refresh`` additionally allows a detached background incremental build. The default model changes only
# through a reviewed evaluation (issue #86 row A13).
SEMANTIC_DEFAULTS = {"enabled": False, "model": "qwen3-embedding:4b", "ollamaUrl": "http://127.0.0.1:11434",
                     "promptProfile": "auto", "queryTimeout": 8, "batchSize": 16, "batchTimeout": 60, "refresh": False}
SEMANTIC_BOUNDS = {"queryTimeout": (0.1, 30), "batchSize": (1, 128), "batchTimeout": (1, 600)}
OBSIDIAN_GIT_ID = "obsidian-git"
OBSIDIAN_GIT_MINIMUM = (2, 39, 0)


def system_path_alias(path: Path) -> bool:
    """OS-owned path aliases that setup accepts in an otherwise symlink-free config path."""
    return sys.platform == "darwin" and path == Path("/var")


def symlinked_config_component(config: Path) -> Path | None:
    """First symlinked component of the agent config path that reviewed setup refuses."""
    return next((part for part in (config, *config.parents) if part.is_symlink() and not system_path_alias(part)), None)


def obsidian_git_diagnostics(vault: Path) -> list[tuple[str, str]]:
    """Statically check that operator-installed Obsidian Git is compatible and enabled.

    Shared by reviewed setup and read-only doctor; it reads only the plugin
    manifest and enabled-plugin list and never contacts the Obsidian app.
    Returns ``(code, message)`` pairs; an empty list means ready.
    """
    obsidian = vault / ".obsidian"
    manifest_path = obsidian / "plugins" / OBSIDIAN_GIT_ID / "manifest.json"
    errors = []
    manifest = None
    manifest_loaded = False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_loaded = True
    except (OSError, UnicodeError, json.JSONDecodeError):
        errors.append(("obsidian-git-missing", "Obsidian Git plugin is missing or has an unreadable manifest; install it in Obsidian"))
    if manifest_loaded:
        if not isinstance(manifest, dict):
            errors.append(("obsidian-git-invalid", "Obsidian Git manifest is invalid; expected a JSON object"))
        else:
            version = manifest.get("version")
            match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version) if isinstance(version, str) else None
            numbers = tuple(int(part) for part in match.groups()) if match else ()
            if manifest.get("id") != OBSIDIAN_GIT_ID or not match or numbers < OBSIDIAN_GIT_MINIMUM:
                errors.append(("obsidian-git-incompatible", "Obsidian Git manifest id/version is incompatible (requires obsidian-git 2.39.0 or newer stable semver)"))
    enabled = []
    try:
        enabled = json.loads((obsidian / "community-plugins.json").read_text(encoding="utf-8"))
        if not isinstance(enabled, list):
            enabled = []
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass
    if OBSIDIAN_GIT_ID not in enabled:
        errors.append(("obsidian-git-disabled", "Obsidian Git is not enabled in .obsidian/community-plugins.json"))
    return errors


def load_config(path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    config_path = Path(path)
    try:
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"cannot load {config_path}: {exc}"
    if not isinstance(value, dict):
        return None, f"invalid {config_path}: config must be a JSON object"
    vault = value.get("vaultPath")
    if vault is not None and not isinstance(vault, str):
        return value, f"invalid {config_path}: vaultPath must be a string or null"
    features = value.get("features")
    if features is not None and not isinstance(features, dict):
        return value, f"invalid {config_path}: features must be an object or null"
    for name in KNOWN_FLAGS:
        flag = (features or {}).get(name)
        if flag is not None and not isinstance(flag, bool):
            return value, f"invalid {config_path}: features.{name} must be a boolean or null"
    return value, None


def auto_recall_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``features.autoRecall``; never raises and never invalidates the config.

    Absent or null means the default (disabled). Any invalid value (non-object,
    non-boolean ``enabled``, non-integer or out-of-bounds count/budget) disables
    recall and reports why; the rest of the config stays usable for wiki writes.
    """
    features = config.get("features") if isinstance(config, dict) else None
    raw = features.get("autoRecall") if isinstance(features, dict) else None
    disabled = {**AUTO_RECALL_DEFAULTS, "valid": True, "error": None}
    if raw is None:
        return disabled
    invalid = lambda message: {**AUTO_RECALL_DEFAULTS, "valid": False, "error": f"features.autoRecall {message}; automatic recall is disabled"}
    if not isinstance(raw, dict):
        return invalid("must be an object or null")
    settings = dict(AUTO_RECALL_DEFAULTS)
    for name in ("enabled", "hybrid"):
        if raw.get(name) is not None:
            if not isinstance(raw[name], bool):
                return invalid(f"{name} must be a boolean")
            settings[name] = raw[name]
    for name, (low, high) in AUTO_RECALL_BOUNDS.items():
        value = raw.get(name)
        if value is None:
            continue
        if type(value) is not int or not low <= value <= high:
            return invalid(f"{name} must be an integer from {low} to {high}")
        settings[name] = value
    return {**settings, "valid": True, "error": None}


def loopback_http_url(value: str) -> bool:
    """A plain ``http`` URL without credentials, query or fragment whose host is localhost or a loopback address."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    try:
        parsed.port
        return parsed.hostname.casefold() == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return parsed.hostname.casefold() == "localhost"


def semantic_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``features.semantic``; never raises and never invalidates the config.

    Absent or null means the defaults (semantic search off). Any invalid value disables semantic search
    and names the offending key; the rest of the config stays usable for wiki writes and BM25.
    """
    features = config.get("features") if isinstance(config, dict) else None
    raw = features.get("semantic") if isinstance(features, dict) else None
    if raw is None:
        return {**SEMANTIC_DEFAULTS, "valid": True, "error": None}

    def invalid(message: str) -> dict[str, Any]:
        return {**SEMANTIC_DEFAULTS, "valid": False, "error": f"features.semantic {message}; semantic search is disabled"}

    if not isinstance(raw, dict):
        return invalid("must be an object or null")
    settings = dict(SEMANTIC_DEFAULTS)
    for name in ("enabled", "refresh"):
        if raw.get(name) is not None:
            if not isinstance(raw[name], bool):
                return invalid(f"{name} must be a boolean")
            settings[name] = raw[name]
    if raw.get("model") is not None:
        if not isinstance(raw["model"], str) or not raw["model"].strip() or len(raw["model"]) > 200:
            return invalid("model must be a non-empty string of at most 200 characters")
        settings["model"] = raw["model"].strip()
    if raw.get("ollamaUrl") is not None:
        if not isinstance(raw["ollamaUrl"], str) or len(raw["ollamaUrl"]) > 300 or not loopback_http_url(raw["ollamaUrl"]):
            return invalid("ollamaUrl must be a plain http URL for localhost or a loopback address")
        settings["ollamaUrl"] = raw["ollamaUrl"]
    if raw.get("promptProfile") is not None:
        if message := profile_setting_error(raw["promptProfile"]):
            return invalid(message)
        settings["promptProfile"] = raw["promptProfile"]
    for name, (low, high) in SEMANTIC_BOUNDS.items():
        value = raw.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            return invalid(f"{name} must be a number from {low} to {high}")
        if name == "batchSize" and type(value) is not int:
            return invalid(f"{name} must be an integer from {low} to {high}")
        settings[name] = value
    return {**settings, "valid": True, "error": None}


def pi_tool_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize Pi-only tool exposure without invalidating shared vault settings."""
    pi = config.get("pi") if config is not None else None
    exposure = "direct"
    error = None
    if pi is not None and not isinstance(pi, dict):
        error = "pi must be an object or null"
    elif isinstance(pi, dict):
        value = pi.get("toolExposure", "direct")
        if value in PI_TOOL_EXPOSURES:
            exposure = value
        else:
            error = "pi.toolExposure must be direct, codemode, or deferred"
    return {"toolExposure": exposure, "valid": error is None, "error": f"{error}; using direct exposure" if error else None}


def repair_target(config_path: str | Path, target_path: str, cwd: str) -> bool:
    """Accept only the selected, existing regular config file, without symlinks."""
    import os
    import stat

    selected = Path(config_path).expanduser()
    target = Path(target_path).expanduser()
    if not selected.is_absolute():
        selected = Path(cwd) / selected
    if not target.is_absolute():
        target = Path(cwd) / target
    selected = Path(os.path.abspath(selected))
    target = Path(os.path.abspath(target))
    if target != selected:
        return False
    try:
        info = target.lstat()
        return stat.S_ISREG(info.st_mode) and target.resolve(strict=True) == selected.resolve(strict=True)
    except (OSError, RuntimeError):
        return False


def with_expanded_vault(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy of the config whose string ``vaultPath`` has a leading ``~`` expanded.

    Shell variables and ``cd`` never expand ``~``, so the hook, the Pi extension
    and the MCP locator read the expanded value from this module's output.
    """
    vault = config.get("vaultPath") if config else None
    if isinstance(vault, str) and vault.startswith("~"):
        return {**config, "vaultPath": os.path.expanduser(vault)}
    return config


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("config")
    parser.add_argument("--repair-target")
    parser.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args()
    value, error = load_config(args.config)
    usable = None if error else value
    result = {"config": with_expanded_vault(value), "error": error, "autoRecall": auto_recall_settings(usable), "semantic": semantic_settings(usable), "pi": pi_tool_settings(usable)}
    if args.repair_target is not None:
        result["repairTarget"] = repair_target(args.config, args.repair_target, args.cwd)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
