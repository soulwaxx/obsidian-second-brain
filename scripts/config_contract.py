"""Shared validation for the Obsidian agent integration config."""
from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import shlex
import stat
import sys
import threading
from pathlib import Path
from typing import Any

from loopback_url import validate_loopback_url
from semantic_profiles import setting_error as profile_setting_error

KNOWN_FLAGS = ("guard", "retrievalRefresh")
REMOVED_FLAGS = ("autoCommit", "toc")  # 3.x keys; only ``setup --configure`` deletes them
PI_TOOL_EXPOSURES = ("direct", "codemode", "deferred")
PI_SKILL_EXPOSURES = ("all", "reduced")
# features.autoRecall is opt-in prompt-time recall. Hooks (Python), the Pi extension
# (TypeScript) and doctor all consume auto_recall_settings() through this module,
# so every reader interprets the value identically.
AUTO_RECALL_DEFAULTS = {"enabled": False, "maxResults": 3, "tokenBudget": 800, "hybrid": False, "compact": False}
AUTO_RECALL_BOUNDS = {"maxResults": (1, 5), "tokenBudget": (200, 2000)}
# features.semantic is the opt-in local embedding search (Ollama on a loopback endpoint). Its model, endpoint,
# timeouts, batching and prompt profile are read from here by every CLI, Pi, MCP, build and evaluation path
# (a per-call option wins); ``enabled`` makes search hybrid by default when the cached model verifies and
# ``refresh`` additionally allows a detached background incremental build. The default model changes only
# through a reviewed evaluation (issue #86 row A13).
SEMANTIC_DEFAULTS = {"enabled": False, "model": "embeddinggemma-2:270m", "ollamaUrl": "http://127.0.0.1:11434",
                     "promptProfile": "auto", "queryTimeout": 8, "batchSize": 16, "batchTimeout": 60, "refresh": False}
SEMANTIC_BOUNDS = {"queryTimeout": (0.1, 30), "batchSize": (1, 128), "batchTimeout": (1, 600)}
OBSIDIAN_GIT_ID = "obsidian-git"
OBSIDIAN_GIT_MINIMUM = (2, 39, 0)
# sync.owner says who syncs the vault. "obsidian-git" (the default when absent) keeps package state in
# <vault>/.vault-meta; "external" (for example a cloud drive) and "none" keep every package-written file outside
# the vault (okf_mw/state_layout.py). This module is the only place that reads or validates the value.
SYNC_OWNERS = ("obsidian-git", "external", "none")
SYNC_OWNER_DEFAULT = "obsidian-git"
# The owners that keep package state outside the vault (okf_mw/state_layout.py: EXTERNAL_OWNERS, pinned equal by tests).
EXTERNAL_SYNC_OWNERS = tuple(owner for owner in SYNC_OWNERS if owner != SYNC_OWNER_DEFAULT)
SYNC_OWNER_INVALID = "sync-owner-invalid"
# Named vault profiles: a profile is a name for a config file. "default" is the standard user config; every other
# name is profiles/<name>.json beside it. Nothing else is a name, so a name can never form a path.
PROFILE_ENV = "OBSIDIAN_AGENT_PROFILE"
PROFILE_OPTION_ENV = "OSB_PROFILE_OPTION"  # the name a --profile option selected, so doctor can say why
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
DEFAULT_PROFILE = "default"
RESERVED_PROFILE = "connect-manifest"  # connect's manifest can lie in profiles/ (connect.py manifest_dir)


class ProfileError(Exception):
    """The selected profile cannot be used: ``profile-conflict``, ``profile-missing`` or ``profile-invalid``.

    Neither a ``ValueError`` nor an ``OSError`` on purpose: no handler of a broken config may turn it into a fallback.
    """

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail
        # The parsed config of an invalid profile file that still names its vault and that no other selection
        # contradicts: only the hook's error paths use it, to report and retain that vault's unfinished writes.
        self.retained: dict[str, Any] | None = None


def user_config_dir() -> Path:
    return (Path.home() / ".config/obsidian-second-brain").absolute()


def check_profile_name(name: str) -> str:
    if not PROFILE_NAME.fullmatch(name):
        raise ProfileError("profile-invalid", f"{name!r} is not a profile name; use {PROFILE_NAME.pattern}")
    if name == RESERVED_PROFILE:
        raise ProfileError("profile-invalid", f"{name!r} is reserved for connect's manifest; choose another profile name")
    return name


def profile_name() -> str | None:
    """The selected profile (``OBSIDIAN_AGENT_PROFILE``, which ``--profile`` sets), or None; blank is unset."""
    value = os.environ.get(PROFILE_ENV, "")
    return check_profile_name(value) if value.strip() else None


def profile_config_path(name: str) -> Path:
    check_profile_name(name)
    return user_config_dir() / ("properties.json" if name == DEFAULT_PROFILE else f"profiles/{name}.json")


def _same_path(first: str | os.PathLike[str], second: str | os.PathLike[str]) -> bool:
    return os.path.realpath(os.path.expanduser(first)) == os.path.realpath(os.path.expanduser(second))


def system_path_alias(path: Path) -> bool:
    """OS-owned path aliases that setup accepts in an otherwise symlink-free config path."""
    return sys.platform == "darwin" and path == Path("/var")


def symlinked_config_component(config: Path) -> Path | None:
    """First symlinked component of the agent config path that reviewed setup refuses."""
    return next((part for part in (config, *config.parents) if os.path.islink(part) and not system_path_alias(part)), None)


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


def _finite_number(text: str) -> float:
    """NaN, Infinity and overflowing numbers are not JSON: the TypeScript readers could not parse them back."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text[:40]} is not a finite number")
    return value


def parse_config(text: str) -> Any:
    """The JSON of a config; every failure is a ``ValueError``."""
    try:
        return json.loads(text, parse_float=_finite_number, parse_constant=_finite_number)
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc


def load_config(path: str | Path, for_guard: bool = False) -> tuple[dict[str, Any] | None, str | None]:
    """``for_guard``: the hook and Pi must neither block on a FIFO nor fail on a vaultPath they cannot pass on."""
    config_path = Path(path)
    try:
        if for_guard and not stat.S_ISREG(config_path.stat().st_mode):
            return None, f"cannot load {config_path}: not a regular file"
        value = parse_config(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, f"cannot load {config_path}: {exc}"
    value, error = validate_config(value, config_path)
    if for_guard and value and isinstance(value.get("vaultPath"), str) and re.search("[\0\ud800-\udfff]", value["vaultPath"]):
        return None, f"invalid {config_path}: vaultPath contains a character that no path can have"
    return value, error


def validate_config(value: Any, config_path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    """Validate already-parsed configuration without reading it again."""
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
    if value.get("python") is not None and not saved_python(value):
        return value, f"invalid {config_path}: python must be an absolute path string or null"
    if (message := sync_owner_error(value)) is not None:
        return value, f"invalid {config_path}: {message}"
    # Last, so this is reported only when the rest is valid and the setup command below is not refused for it.
    for name in REMOVED_FLAGS:
        if name in (features or {}):
            return value, (f"invalid {config_path}: features.{name} has been removed; "
                           f"preview its removal with: `{_removal_command(value, config_path)}`")
    return value, None


def _removal_command(value: dict[str, Any], config_path: str | Path) -> str:
    """The shell command previewing the reviewed setup that deletes the removed keys, for the same vault and config.

    Setup keeps the stored ``sync.owner``, so no ``--sync-owner`` is needed. It refuses a symlinked config path,
    so such a config is named by the file it resolves to.
    """
    config = Path(config_path).expanduser().absolute()
    if symlinked_config_component(config) is not None:
        config = Path(os.path.realpath(config))
    # vaultPath first: setup refuses a --vault other than the one the config selects.
    vault = os.path.expanduser(value.get("vaultPath") or os.environ.get("OBSIDIAN_VAULT_PATH", "").strip())
    if not os.path.isabs(vault):
        vault = "<absolute-vault-path>"
    argv = [sys.executable, str(Path(__file__).resolve().with_name("obsidian-second-brain.py")),
            "setup", "--vault", vault, "--configure"]
    return env_prefix(selection_env(config)) + shlex.join(argv)


def saved_python(config: Any) -> str:
    """The interpreter a config names (``python``), as given (a venv's python must stay the venv's path), else "".

    It applies even when other settings are invalid, so the launchers judge a broken config with the same one.
    scripts/obsidian-second-brain.mjs and extensions/wiki.ts read this one key themselves: they need it to start
    Python at all. The hook starts from the line setup writes and takes this function's answer.
    """
    path = config.get("python") if isinstance(config, dict) else None
    usable = isinstance(path, str) and os.path.isabs(path) and not re.search("[\0\ud800-\udfff]", path)
    return path if usable else ""


def sync_owner_error(config: Any) -> str | None:
    """``sync-owner-invalid: ...`` when ``sync`` or ``sync.owner`` has the wrong type or an unknown value, else None."""
    sync = config.get("sync") if isinstance(config, dict) else None
    if sync is None:
        return None
    if not isinstance(sync, dict):
        return f"{SYNC_OWNER_INVALID}: sync must be an object or null"
    owner = sync.get("owner")
    if owner is not None and (not isinstance(owner, str) or owner not in SYNC_OWNERS):
        return f"{SYNC_OWNER_INVALID}: sync.owner must be one of {', '.join(SYNC_OWNERS)}"
    return None


def sync_settings(config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``sync.owner``; never raises. Absent or null is ``obsidian-git``.

    An invalid value reports ``valid: false`` with the ``sync-owner-invalid`` message and ``owner: None``, so
    nothing can fall back to a layout the operator did not choose (``validate_config`` refuses such a config).
    """
    if (message := sync_owner_error(config)) is not None:
        return {"owner": None, "valid": False, "error": message}
    sync = config.get("sync") if isinstance(config, dict) else None
    owner = sync.get("owner") if isinstance(sync, dict) else None
    return {"owner": owner or SYNC_OWNER_DEFAULT, "valid": True, "error": None}


_STATE_LAYOUT_LOCK = threading.Lock()


def load_state_layout():
    """The ``okf_mw/state_layout.py`` module, or None when it is not installed next to this package.

    Searched in the package's own ``skills/wiki/scripts/okf_mw`` and then in ``WIKI_MIDDLEWARE_DIR`` (the
    override the hook, tests and relocated middleware already use). Registered as ``state_layout`` so the
    middleware's bare ``import state_layout`` shares the same module; loading is serialized so a concurrent
    caller never sees a half-initialized module.
    """
    with _STATE_LAYOUT_LOCK:
        module = sys.modules.get("state_layout")
        if module is not None and hasattr(module, "agreement_message"):
            return module
        directories = [Path(__file__).resolve().parents[1] / "skills/wiki/scripts/okf_mw"]
        if os.environ.get("WIKI_MIDDLEWARE_DIR"):
            directories.append(Path(os.environ["WIKI_MIDDLEWARE_DIR"]))
        for directory in directories:
            source = directory / "state_layout.py"
            if not os.path.isfile(source):
                continue
            spec = importlib.util.spec_from_file_location("state_layout", str(source))
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules["state_layout"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop("state_layout", None)
                raise
            return module
        return None


def state_agreement(config: dict[str, Any] | None, vault: str | os.PathLike[str] | None) -> str | None:
    """``"<code>: <detail>"`` when the configured ``sync.owner`` and the vault's state layout disagree, else None.

    Every entry point that writes state calls this before its first write and refuses on a non-None result
    (``state-layout-missing``, ``-unexpected``, ``-mismatch``, ``-unsafe``, ``-invalid``, or ``sync-owner-invalid``).
    When ``state_layout.py`` cannot be found the default owner keeps the unchanged ``.vault-meta`` behaviour and an
    external owner is refused (``state-layout-unavailable``) rather than guessed.
    """
    if vault is None:
        return None
    settings = sync_settings(config)
    if not settings["valid"]:
        return settings["error"]
    layout = load_state_layout()
    if layout is None:
        if settings["owner"] == SYNC_OWNER_DEFAULT:
            return None
        return "state-layout-unavailable: the state layout module is not installed; refusing to write state into the vault"
    return layout.agreement_message(vault, settings["owner"])


def state_report(config: dict[str, Any] | None, override: str | None = None) -> dict[str, Any]:
    """The state view of the selected vault (``OBSIDIAN_VAULT_PATH`` style override wins over ``vaultPath``).

    ``lifecycleDir`` is where run snapshots live for that vault in the layout it resolves to; ``agreement`` is
    ``state_agreement``; ``markerOwner`` is the owner an external marker records (None without a marker). Used by the hook and the Pi extension so they decide from the same rule as the CLI.
    """
    selected = (override or "").strip() or (config.get("vaultPath") if isinstance(config, dict) else None)
    if not isinstance(selected, str) or not selected.strip():
        return {"vault": None, "kind": None, "lifecycleDir": None, "agreement": None, "markerOwner": None}
    vault = os.path.realpath(os.path.expanduser(selected))
    layout_module = load_state_layout()
    if layout_module is None:
        return {"vault": vault, "kind": None, "lifecycleDir": os.path.join(vault, ".vault-meta", "lifecycle"),
                "agreement": state_agreement(config, vault), "markerOwner": None}
    try:
        layout = layout_module.resolve(vault, tolerate_unsafe_root=True)
        kind, lifecycle, marker_owner = layout.kind, str(layout.lifecycle), layout.sync_owner
    except OSError:  # a marker problem (StateLayoutError); ``agreement`` below names it
        kind, lifecycle, marker_owner = None, None, None
    return {"vault": vault, "kind": kind, "lifecycleDir": lifecycle, "agreement": state_agreement(config, vault),
            "markerOwner": marker_owner}


def default_config_path(explicit: str | os.PathLike[str] | None = None,
                        configure_vault: str | os.PathLike[str] | None = None) -> Path:
    """The one rule that selects a config, for every client.

    Without a profile: ``explicit`` (a config option), else ``OBSIDIAN_AGENT_CONFIG``, else the standard user config.
    With one: its file, and only when every other selection agrees with it. The file must be usable and name a
    vault; there is no fallback. Raises ``ProfileError``. ``configure_vault`` is the vault a
    ``setup --configure`` run sets up: only that run may create a missing profile or repair one it can repair.
    """
    name = profile_name()
    if name is None:
        return Path(explicit or os.environ.get("OBSIDIAN_AGENT_CONFIG") or user_config_dir() / "properties.json").expanduser().absolute()
    path = profile_config_path(name)
    for source, other in (("the config option", explicit), ("OBSIDIAN_AGENT_CONFIG", os.environ.get("OBSIDIAN_AGENT_CONFIG"))):
        if other and str(other).strip() and not _same_path(other, path):
            raise ProfileError("profile-conflict", f"profile {name!r} selects {path}, but {source} names {other}")
    vault = None
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        if configure_vault is None:
            raise ProfileError("profile-missing", f"profile {name!r} does not exist: there is no {path}") from None
    except OSError as exc:  # unreadable is not missing
        raise ProfileError("profile-invalid", f"profile {name!r}: cannot load {path}: {exc}") from None
    else:
        if not stat.S_ISREG(mode):  # reading a FIFO would block
            raise ProfileError("profile-invalid", f"profile {name!r}: {path} is not a file")
        value, error = load_config(path, for_guard=True)
        features = value.get("features") if value else None
        if configure_vault is not None and error and isinstance(features, dict):  # setup deletes the removed keys
            kept = {key: flag for key, flag in features.items() if key not in REMOVED_FLAGS}
            value, error = validate_config({**value, "features": kept}, path)
        if error:
            refusal = ProfileError("profile-invalid", f"profile {name!r}: {error}")
            named = (value or {}).get("vaultPath")
            override = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
            if isinstance(named, str) and named.strip() and (not override or _same_path(override, named)):
                refusal.retained = value
            raise refusal
        vault = (value or {}).get("vaultPath")
        if not (isinstance(vault, str) and vault.strip()):
            if configure_vault is None:
                raise ProfileError("profile-invalid", f"profile {name!r}: {path} names no vaultPath")
            vault = None
    vault = vault or configure_vault
    override = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    if override and not _same_path(override, vault):
        raise ProfileError("profile-conflict", f"profile {name!r} selects the vault {vault}, but OBSIDIAN_VAULT_PATH names {override}")
    return path


def select_profile_option(argv: list[str]) -> list[str]:
    """Take ``--profile NAME`` out of a command line and select that profile for this process and its children."""
    rest, names, remaining = [], [], iter(argv)
    for argument in remaining:
        if argument == "--":
            rest += [argument, *remaining]
        elif argument == "--profile" or argument.startswith("--profile="):
            names.append(argument.partition("=")[2] if "=" in argument else next(remaining, ""))
        else:
            rest.append(argument)
    if not names:
        return rest
    selected = os.environ.get(PROFILE_ENV, "")
    for name in names:
        check_profile_name(name)
        if name != names[0]:
            raise ProfileError("profile-conflict", f"--profile names both {names[0]!r} and {name!r}")
    if selected.strip() and selected != names[0]:
        raise ProfileError("profile-conflict", f"--profile names {names[0]!r}, but {PROFILE_ENV} names {selected!r}")
    os.environ[PROFILE_ENV] = os.environ[PROFILE_OPTION_ENV] = names[0]
    return rest


def _profile_entry(name: str) -> dict[str, Any]:
    """One profile for doctor: nothing of the file but its vaultPath, and no page of any vault is opened."""
    path = profile_config_path(name)
    entry: dict[str, Any] = {"name": name, "config": str(path), "vault": None, "valid": False, "code": "profile-invalid"}
    try:
        regular = stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        entry["code"] = "profile-missing"
    except OSError:
        pass
    else:
        if regular:
            value, error = load_config(path, for_guard=True)
            vault = (with_expanded_vault(value) or {}).get("vaultPath")
            if isinstance(vault, str) and vault.strip():
                entry["vault"] = vault
                if not error:
                    entry.update(valid=True, code=None)
    return entry


def profile_report(config_file: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Doctor's ``profiles`` section: which config is active and why, and every profile. None without profiles."""
    selected = os.environ.get(PROFILE_ENV, "")
    selected = selected if selected.strip() else None
    directory = user_config_dir() / "profiles"
    error = None
    try:
        names = sorted(entry[:-len(".json")] for entry in os.listdir(directory) if entry.endswith(".json"))
    except FileNotFoundError:
        names = []
    except OSError as exc:
        names, error = [], f"cannot list {directory}: {exc}"
    names = [name for name in names if PROFILE_NAME.fullmatch(name) and name not in (DEFAULT_PROFILE, RESERVED_PROFILE)]
    if not (selected or names or error):
        return None
    entries = [_profile_entry(name) for name in (DEFAULT_PROFILE, *names)]
    if entries[0]["code"] == "profile-missing":  # there is no properties.json to list
        del entries[0]
    current = os.path.abspath(config_file)
    environment = os.environ.get("OBSIDIAN_AGENT_CONFIG")
    if selected:
        source = "--profile" if os.environ.get(PROFILE_OPTION_ENV) == selected else PROFILE_ENV
    elif environment and os.path.abspath(os.path.expanduser(environment)) == current:
        source = "OBSIDIAN_AGENT_CONFIG"
    else:
        source = "default" if current == str(user_config_dir() / "properties.json") else "--config"
    name = selected or next((entry["name"] for entry in entries if entry["config"] == current), None)
    return {"active": {"name": name, "source": source, "config": current}, "entries": entries,
            **({"error": error} if error else {})}


def selection_env(config_path: str | os.PathLike[str]) -> dict[str, str]:
    """The variables a printed command needs to select the same config when pasted into a fresh shell.

    Without a selected profile that is ``OBSIDIAN_AGENT_CONFIG`` alone, as before profiles. A selected profile is
    named too; a file that is not the profile's own (a symlink target) blanks the profile instead.
    """
    env = {"OBSIDIAN_AGENT_CONFIG": str(config_path)}
    value = os.environ.get(PROFILE_ENV, "")
    if not value.strip() or not PROFILE_NAME.fullmatch(value):
        return env
    own = os.path.abspath(config_path) == str(profile_config_path(value))
    return {PROFILE_ENV: value if own else "", **env}


def env_prefix(env: dict[str, str]) -> str:
    return "".join(f"{key}={shlex.quote(value)} " for key, value in env.items())


def selected_state_agreement(vault: str | os.PathLike[str], config: str | os.PathLike[str] | None = None) -> str | None:
    """``state_agreement`` against a config file, for entry points that write without being handed the config's owner.

    An explicit ``config`` is always compared (a missing file reads as an empty config). Without one the hook's
    selection applies (``default_config_path``): nothing is compared when that file does not exist (today's
    behaviour, the default ``obsidian-git`` owner) or when it selects another vault (``OBSIDIAN_VAULT_PATH`` over
    ``vaultPath``); an unreadable or invalid config is returned as its error, like the hook's fail-closed config
    error. The owner of a vault another config selected is unknown, so a state layout that does not resolve strictly
    (``state-layout-unsafe`` and the other named codes) is refused for it. Callers resolve tolerantly only after
    this returned None, which establishes ``obsidian-git`` (agreed, or no config file) or a strictly resolving root.
    """
    explicit = config is not None
    try:
        path = default_config_path(config)
    except ProfileError as exc:
        return str(exc)
    if explicit:
        path = Path(config).expanduser().absolute()
    else:
        try:  # only these two mean "no config"; os.path.isfile also answers False for one it may not read
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            return f"cannot load {path}: {exc}"
    value, error = load_config(path, for_guard=not explicit)  # for_guard: never open a pipe or a directory
    if not explicit and value is not None:
        selected = (os.environ.get("OBSIDIAN_VAULT_PATH") or "").strip() or with_expanded_vault(value).get("vaultPath")
        if not isinstance(selected, str) or not selected.strip() or \
                os.path.realpath(os.path.expanduser(selected)) != os.path.realpath(vault):
            layout_module = load_state_layout()
            if layout_module is None:
                return None
            try:
                layout_module.resolve(vault)
            except layout_module.StateLayoutError as exc:
                return str(exc)
            return None
    return error or state_agreement(value, Path(vault).resolve(strict=True))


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
    for name in ("enabled", "hybrid", "compact"):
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
        if not isinstance(raw["ollamaUrl"], str) or len(raw["ollamaUrl"]) > 300:
            return invalid("ollamaUrl must be a string of at most 300 characters")
        try:
            validate_loopback_url(raw["ollamaUrl"])
        except ValueError as exc:
            return invalid(f"ollamaUrl: {exc}")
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
    """Normalize Pi-only tool and skill exposure without invalidating shared vault settings."""
    pi = config.get("pi") if config is not None else None
    exposure = "direct"
    skills = "all"
    errors = []
    if pi is not None and not isinstance(pi, dict):
        errors.append("pi must be an object or null; using direct exposure")
    elif isinstance(pi, dict):
        value = pi.get("toolExposure", "direct")
        if value in PI_TOOL_EXPOSURES:
            exposure = value
        else:
            errors.append("pi.toolExposure must be direct, codemode, or deferred; using direct exposure")
        value = pi.get("skillExposure", "all")
        if value in PI_SKILL_EXPOSURES:
            skills = value
        else:
            errors.append("pi.skillExposure must be all or reduced; listing all wiki skills")
    return {"toolExposure": exposure, "skillExposure": skills, "valid": not errors, "error": "; ".join(errors) or None}


def _tool_path(path: str) -> str:
    """Expand ``~`` and ``~/`` only: file tools take ``~name`` literally."""
    return os.path.expanduser(path) if path == "~" or path.startswith("~/") else path


def repair_target(config_path: str | Path, target_path: str, cwd: str) -> bool:
    """Accept only the selected, existing regular config file, without symlinks."""
    selected = Path(config_path).expanduser()
    target = Path(_tool_path(target_path))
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


def _is_wiki_folder(folder: Path) -> bool:
    """``wiki/``, or another spelling that a case-insensitive filesystem opens as (or would create as) that folder."""
    if folder.name.casefold() != "wiki":
        return False
    try:
        return folder.name == "wiki" or folder.samefile(folder.parent / "wiki")
    except FileNotFoundError:
        return not os.path.lexists(folder) and not os.path.lexists(folder.parent / "wiki")


def _looks_like_vault(folder: Path) -> bool:
    """Whether ``folder`` has ``.obsidian/``, ``.vault-meta/`` or an external state marker."""
    if os.path.isdir(folder / ".obsidian") or os.path.isdir(folder / ".vault-meta"):
        return True
    layout = load_state_layout()
    if layout is None:
        return True  # the marker cannot be looked up
    try:
        return layout.registered(folder)
    except layout.StateLayoutError:
        return True  # a marker or state root that cannot be read proves nothing


def unknown_vault_refuses(config_path: str | Path, target_path: str, cwd: str) -> bool:
    """Whether a file-tool write must wait for the repair of an invalid config that names no usable vault.

    The hook and the Pi extension ask only in that state. Any vault may then be the selected one, so Markdown pages
    and evidence ledgers under the ``wiki/`` folder of anything that looks like a vault are refused; the selected
    config stays writable. The path as written and what it resolves to are both judged.
    """
    if repair_target(config_path, target_path, cwd):
        return False
    written = os.path.join(cwd, _tool_path(target_path))
    for spelling in {os.path.normpath(written), os.path.realpath(written), os.path.realpath(os.path.normpath(written))}:
        target = Path(spelling)
        name = target.name.casefold()
        for folder in target.parents:
            if not _is_wiki_folder(folder):
                continue
            ledger = name.endswith(".json") and [part.casefold() for part in target.relative_to(folder).parts[:2]] == ["meta", "evidence"]
            if (name.endswith(".md") or ledger) and _looks_like_vault(folder.parent):
                return True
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
    parser.add_argument("--unknown-vault-write")
    parser.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args()
    override = os.environ.get("OBSIDIAN_VAULT_PATH")
    try:
        if profile_name() is not None:
            default_config_path(args.config)
        value, error = load_config(args.config, for_guard=True)
    except ProfileError as exc:  # no config and no vault: a caller must not go on with either
        value, error, override = None, str(exc), None
    usable = None if error else value
    result = {"config": with_expanded_vault(value), "error": error, "autoRecall": auto_recall_settings(usable), "semantic": semantic_settings(usable), "pi": pi_tool_settings(usable),
              "sync": sync_settings(usable), "state": state_report(usable, override)}
    if args.repair_target is not None:
        result["repairTarget"] = repair_target(args.config, args.repair_target, args.cwd)
    if args.unknown_vault_write is not None:
        result["refused"] = unknown_vault_refuses(args.config, args.unknown_vault_write, args.cwd)
    try:
        text = json.dumps(result)
    except RecursionError:  # some Python versions parse deeper nesting than they can write
        vault = (value or {}).get("vaultPath")
        result.update(config={"vaultPath": vault if isinstance(vault, str) else None}, error=error or f"cannot load {args.config}: nested too deeply")
        text = json.dumps(result)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
