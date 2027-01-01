#!/usr/bin/env python3
"""Reviewed, ordered, recoverable vault batches (not filesystem-wide atomic)."""
from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import errno
import difflib
import fcntl
import hashlib
import io
import json
import os
import re
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import tempfile
import uuid
from typing import Any
from urllib.parse import quote
from module_loading import load_source
import retrieval_policy

LIFECYCLE = load_source("wiki_batch_lifecycle", str(Path(__file__).with_name("wiki_lifecycle.py")))
CONFIG = load_source("wiki_batch_config", str(Path(__file__).with_name("config_contract.py")))
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
MIDDLEWARE = PACKAGE_ROOT / "skills/wiki/scripts/okf_mw"
SECRETS = load_source("wiki_batch_secret_scan", str(MIDDLEWARE / "secret_scan.py"))
# ownership.py is also loaded by standalone sync, with its sibling imports on the script path.
sys.path.insert(0, str(MIDDLEWARE))
try:
    OWNERSHIP = load_source("wiki_batch_ownership", str(MIDDLEWARE / "ownership.py"))
finally:
    sys.path.remove(str(MIDDLEWARE))
PATHS = load_source("wiki_batch_paths", str(MIDDLEWARE / "okf_paths.py"))
LEDGER = load_source("wiki_batch_evidence_ledger", str(Path(__file__).with_name("evidence_ledger.py")))
BM25_SCRIPT = PACKAGE_ROOT / "scripts/bm25-index.py"
# `okf-upgrade` is CLI-only (never an MCP or Pi tool): wiki-page rules plus the root `wiki/index.md`, whose
# `okf_version` only that command changes (`scripts/okf_upgrade.py`).
AUTHORITIES = {"wiki-page", "okf-upgrade", "source-capture", "wiki-ledger"}
PAGE_AUTHORITIES = {"wiki-page", "okf-upgrade"}
ROOT_INDEX = "wiki/index.md"
REVIEW_DIFF_CHARS = 1500  # per-path excerpt in review(); keeps the MCP inspect summary far below the 64 KiB result cap


class BatchError(RuntimeError):
    pass


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require_valid_config(config: Path) -> None:
    _value, error = CONFIG.load_config(Path(config).expanduser().absolute())
    if error:
        raise BatchError("invalid selected integration config: " + error)


def require_state_agreement(vault: Path, config: Path) -> None:
    """Refuse when the config's sync.owner disagrees with the vault's state layout, before any state is written."""
    value, error = CONFIG.load_config(Path(config).expanduser().absolute())
    if error:
        raise BatchError("invalid selected integration config: " + error)
    if message := CONFIG.state_agreement(value, vault):
        raise BatchError(message)


def config_identity(config: Path) -> dict[str, str | None]:
    config = config.expanduser().absolute()
    require_valid_config(config)
    try:
        content = config.read_bytes()
    except FileNotFoundError:
        content = None
    except OSError as exc:
        raise BatchError(f"cannot bind approval to config: {exc}") from exc
    return {"path": str(config), "sha256": sha(content) if content is not None else None}


def validate_bundle(bundle: Any) -> dict:
    if not isinstance(bundle, dict) or set(bundle) != {"version", "operations"} or bundle.get("version") != 1:
        raise BatchError("bundle must be a version-1 object with an operations list")
    operations = bundle["operations"]
    if not isinstance(operations, list) or not operations:
        raise BatchError("operations must be a nonempty list")
    for op in operations:
        if not isinstance(op, dict) or set(op) != {"path", "expectedHash", "content"}:
            raise BatchError("each operation must contain exactly path, expectedHash, and content")
        if not isinstance(op["path"], str) or not isinstance(op["content"], str):
            raise BatchError("operation path and content must be strings")
        expected = op["expectedHash"]
        if expected is not None:
            if not isinstance(expected, str) or len(expected) != 64:
                raise BatchError("expectedHash must be a SHA-256 hex digest or null for absence")
            try:
                int(expected, 16)
            except ValueError as exc:
                raise BatchError("expectedHash must be a SHA-256 hex digest") from exc
    return bundle


def _authority_path(authority: str, rel: PurePosixPath) -> None:
    parts = rel.parts
    if authority in PAGE_AUTHORITIES:
        if len(parts) < 2 or parts[0] != "wiki" or not rel.name.lower().endswith(".md"):
            raise BatchError(f"{authority} authority is limited to Markdown under wiki/")
        if not (authority == "okf-upgrade" and rel.as_posix() == ROOT_INDEX):
            if rel.name.casefold() in {"index.md", "log.md", "_plan.md"}:
                raise BatchError("index.md, log.md, and _plan.md are lifecycle/middleware-owned")
            if any(part.startswith(".") for part in parts[1:]):
                raise BatchError("hidden wiki paths are not batch destinations")
    elif authority == "source-capture":
        if len(parts) < 3 or parts[:2] != (".raw", "agent-captures") or rel.suffix.casefold() not in {".md", ".txt"}:
            raise BatchError("source-capture authority is limited to Markdown/text beneath .raw/agent-captures/")
    elif authority == "wiki-ledger":
        if len(parts) < 4 or parts[:3] != ("wiki", "meta", "evidence") or not rel.name.endswith(".json"):
            raise BatchError("wiki-ledger authority is limited to JSON beneath wiki/meta/evidence/")
    else:
        raise BatchError("unknown batch authority")
    if any(part in {"", ".", ".."} for part in parts):
        raise BatchError("unsafe destination path")


def _validate_paths(operations: list[dict], authority: str) -> None:
    folded: dict[str, str] = {}
    directory_spellings: dict[str, str] = {}
    parts_by_path = []
    for op in operations:
        raw = op["path"]
        rel = PurePosixPath(raw)
        if rel.is_absolute() or "\\" in raw or not raw or rel.as_posix() != raw:
            raise BatchError("destination must be a canonical vault-relative POSIX path")
        _authority_path(authority, rel)
        key = "/".join(PATHS.path_identity(part) for part in rel.parts)
        if key in folded:
            raise BatchError(f"duplicate or case-colliding destinations: {folded[key]} and {raw}")
        folded[key] = raw
        for depth in range(1, len(rel.parts)):
            prefix = rel.parts[:depth]
            folded_prefix = "/".join(PATHS.path_identity(part) for part in prefix)
            spelling = "/".join(prefix)
            prior = directory_spellings.setdefault(folded_prefix, spelling)
            if prior != spelling:
                raise BatchError(f"case-insensitive directory collision: {prior} and {spelling}")
        parts_by_path.append((raw, tuple(PATHS.path_identity(part) for part in rel.parts)))
    for i, (left, left_parts) in enumerate(parts_by_path):
        for right, right_parts in parts_by_path[i + 1:]:
            shorter = min(len(left_parts), len(right_parts))
            if left_parts[:shorter] == right_parts[:shorter]:
                raise BatchError(f"ancestor-conflicting destinations: {left} and {right}")
    if authority == "source-capture" and any(op["expectedHash"] is not None for op in operations):
        raise BatchError("source captures are immutable create-only operations")


def _target(vault: Path, raw: str, authority: str, create_dirs: bool = False, allow_missing: bool = False) -> tuple[Path, int | None, str]:
    rel = PurePosixPath(raw)
    _authority_path(authority, rel)
    vault = vault.resolve(strict=True)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(vault, flags)
    try:
        for depth, part in enumerate(rel.parts[:-1]):
            names = os.listdir(fd)
            if any(name != part and PATHS.path_identity(name) == PATHS.path_identity(part) for name in names):
                raise BatchError(f"case-insensitive destination collision at {part}")
            if part not in names and not PATHS.is_valid_new_name(part):
                raise BatchError(f"invalid new destination name: {part!r}")
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if create_dirs:
                    os.mkdir(part, 0o777, dir_fd=fd)
                    child = os.open(part, flags, dir_fd=fd)
                elif allow_missing:
                    if any(not PATHS.is_valid_new_name(item) for item in rel.parts[depth + 1:]):
                        raise BatchError("invalid new destination name")
                    os.close(fd)
                    return vault / Path(*rel.parts), None, rel.parts[-1]
                else:
                    raise
            except OSError as exc:
                raise BatchError(f"unsafe destination parent {part}: {exc}") from exc
            os.close(fd)
            fd = child
        name = rel.parts[-1]
        names = os.listdir(fd)
        if any(item != name and PATHS.path_identity(item) == PATHS.path_identity(name) for item in names):
            raise BatchError(f"case-insensitive destination collision at {name}")
        if name not in names and not PATHS.is_valid_new_name(name):
            raise BatchError(f"invalid new destination name: {name!r}")
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise BatchError("destination exists and is not a regular file")
        except FileNotFoundError:
            pass
        return vault / Path(*rel.parts), fd, name
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _read_at(parent: int, name: str) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BatchError(f"cannot read target safely: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BatchError("target is not a regular file")
        chunks = []
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            while chunk := stream.read(1024 * 1024):
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)


def _validator_problem(draft: Path, wiki: Path) -> str | None:
    """What `validate.py DRAFT --wiki WIKI` would print for an invalid page, or None when it is valid.

    In process, like the lifecycle's own page validation: a subprocess per page and per approval pass made large
    batches (the 300-page `okf-upgrade`) slow. The result and its text are the CLI's (`json.dumps(result)`)."""
    try:
        result = LIFECYCLE.validator_module(MIDDLEWARE / "validate.py").validate_file(str(draft), str(wiki))
    except LIFECYCLE.LifecycleError:
        raise
    except Exception as exc:  # a validator crash refuses that draft, as a failing validate.py process did
        return f"validator failed: {exc}"
    return None if result["valid"] else json.dumps(result)


_CURRENT = object()  # _validate_draft: read the destination's current bytes on demand


def _current_bytes(vault: Path, op: dict, authority: str) -> bytes | None:
    _, parent, name = _target(vault, op["path"], authority, allow_missing=True)
    try:
        return _read_at(parent, name) if parent is not None else None
    finally:
        if parent is not None:
            os.close(parent)


def _validate_draft(vault: Path, op: dict, authority: str, preimage: bytes | None | object = _CURRENT) -> None:
    """Validate a draft. `preimage` is the destination's text before the batch (default: read it now)."""
    content = op["content"]
    if authority in PAGE_AUTHORITIES | {"wiki-ledger"}:
        # Refuse before approval and again before publication/recovery; apply,
        # recover, and every client wrapper reach this function. Only findings new
        # relative to the current destination are refused, so migrating or
        # re-baselining a legacy page that already matches is not blocked.
        page = authority in PAGE_AUTHORITIES
        if SECRETS.refusal_for_content(op["path"], content, page=page):
            if preimage is _CURRENT:
                preimage = _current_bytes(vault, op, authority)
            baseline = preimage.decode("utf-8", errors="replace") if preimage is not None else None
            refusal = SECRETS.refusal_for_content(op["path"], content, page=page, baseline=baseline)
            if refusal:
                raise BatchError(refusal)
    if authority in PAGE_AUTHORITIES:
        if not (vault / "wiki").is_dir() or (vault / "wiki").is_symlink():
            raise BatchError("wiki directory is missing or symlinked")
        if op["path"] == ROOT_INDEX:
            # The bundle's own root index: validate it where it would live (named index.md under a `wiki` directory).
            with tempfile.TemporaryDirectory() as staging:
                draft = Path(staging) / ROOT_INDEX
                draft.parent.mkdir()
                draft.write_text(content, encoding="utf-8", newline="")
                problem = _validator_problem(draft, draft.parent)
            if problem:
                raise BatchError("draft root index failed OKF validation: " + problem)
            return
        fd, temp = tempfile.mkstemp(suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
            # The draft lives in a temp file, so name the bundle whose okf_version selects the rules.
            problem = _validator_problem(Path(temp), vault / "wiki")
            if problem:
                raise BatchError("draft page failed OKF validation: " + problem)
        finally:
            os.unlink(temp)
    elif authority == "wiki-ledger":
        try:
            parsed = LEDGER.decode_record(content, PurePosixPath(op["path"]).stem)
            if op["path"] != LEDGER.record_path(parsed):
                raise BatchError("ledger destination must match the canonical evidence ledger path")
        except json.JSONDecodeError as exc:
            raise BatchError(f"ledger draft is not valid JSON: {exc}") from exc
        except (ValueError, TypeError) as exc:
            raise BatchError(f"ledger draft failed evidence schema validation: {exc}") from exc
    elif authority == "source-capture" and (not content or "\x00" in content):
        raise BatchError("source capture draft must be nonempty text without NUL bytes")


def _journal_preimages(journal: dict) -> dict[str, bytes | None]:
    return {entry["path"]: (base64.b64decode(entry["beforeContent"]) if entry["beforeContent"] is not None else None)
            for entry in journal["entries"]}


def _ledger_files(vault: Path, *, reject_hardlinks: bool = False) -> dict[str, bytes]:
    """Safely enumerate ledger bytes without parsing records or following links."""
    vault = Path(vault).resolve(strict=True)
    probe = os.open(vault, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        for part in ("wiki", "meta", "evidence"):
            names = os.listdir(probe)
            matching = [name for name in names if name.casefold() == part.casefold()]
            if matching and matching != [part]:
                raise BatchError(f"case-insensitive ledger namespace collision at {part}")
            if not matching:
                return {}
            child = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=probe)
            os.close(probe)
            probe = child
    except OSError as exc:
        raise BatchError(f"evidence ledger namespace is unsafe: {exc}") from exc
    finally:
        os.close(probe)
    try:
        directory_fd = LIFECYCLE.secure_dir(vault / "wiki/meta/evidence", create=False)
    except OSError as exc:
        raise BatchError(f"evidence ledger namespace is unsafe: {exc}") from exc
    try:
        names = os.listdir(directory_fd)
        folded: dict[str, str] = {}
        record_names = []
        for name in names:
            key = name.casefold()
            if key in folded:
                raise BatchError(f"case-insensitive ledger filename collision: {folded[key]} and {name}")
            folded[key] = name
            if re.fullmatch(r"\.batch-stage-[0-9a-f-]{36}-[0-9a-f]{32}", name):
                stage = _open_stage(directory_fd, name)
                os.close(stage)
                continue
            if re.fullmatch(r"\.batch-[0-9a-f-]{36}-[0-9a-f]{32}\.tmp", name):
                try:
                    temp_fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory_fd)
                    try:
                        if not stat.S_ISREG(os.fstat(temp_fd).st_mode):
                            raise BatchError("ledger batch temporary entry is not a regular file")
                    finally:
                        os.close(temp_fd)
                except OSError as exc:
                    raise BatchError("ledger batch temporary entry is unsafe") from exc
                continue
            if not name.endswith(".json") or name[:-5] != name[:-5].casefold():
                raise BatchError(f"noncanonical ledger filename: {name}")
            record_names.append(name)
        result: dict[str, bytes] = {}
        for name in record_names:
            try:
                fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=directory_fd)
            except OSError as exc:
                raise BatchError(f"cannot open ledger record safely: {name}") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise BatchError(f"ledger record is not a regular file: {name}")
                if reject_hardlinks and info.st_nlink != 1:
                    raise BatchError("ledger record has hardlink aliases")
                chunks = []
                with os.fdopen(fd, "rb") as stream:
                    fd = -1
                    while chunk := stream.read(1024 * 1024):
                        chunks.append(chunk)
                result[name] = b"".join(chunks)
            finally:
                if fd >= 0:
                    os.close(fd)
        return result
    finally:
        os.close(directory_fd)


def _ledger_snapshot(vault: Path) -> dict[str, tuple[dict, bytes]]:
    files = _ledger_files(vault)
    result = {}
    for name, raw in files.items():
        try:
            value = LEDGER.decode_record(raw, name[:-5], check_source_identity=False)
            if LEDGER.record_path(value).rsplit("/", 1)[-1] != name:
                raise ValueError("record path does not match canonical filename")
        except (ValueError, TypeError) as exc:
            raise BatchError(f"invalid ledger record {name}: {exc}") from exc
        result[value["id"]] = (value, raw)
    return result


def _page_batch_evidence(vault: Path, batch_id: str, page: str, page_hash: str, outcome: str) -> None:
    try:
        uuid.UUID(batch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise BatchError("baseline references an invalid page batch ID") from exc
    journal = _load_journal(vault, batch_id)
    if journal["authority"] != "wiki-page" or journal["phase"] != "complete":
        raise BatchError("baseline requires a completed wiki-page authority batch")
    entry = next((item for item in journal["entries"] if item["path"] == page), None)
    if (entry is None or entry["state"] != "published" or entry["afterHash"] != page_hash
            or (outcome == "no-change") != (entry["beforeHash"] == entry["afterHash"])):
        raise BatchError("baseline page batch does not publish the referenced page bytes and outcome")
    path, parent, name = _target(vault, page, "wiki-page", allow_missing=True)
    try:
        current = _read_at(parent, name) if parent is not None else None
    finally:
        if parent is not None:
            os.close(parent)
    if current is None or sha(current) != page_hash:
        raise BatchError("baseline page bytes no longer match the completed page batch")


def _validate_ledger_operations(vault: Path, operations: list[dict], *, publication: bool = False,
                                original_preimages: dict[str, bytes | None] | None = None,
                                history_starts: dict[str, int] | None = None,
                                check_current_asset_locator: bool = True,
                                current_batch_id: str | None = None) -> None:
    ensure_no_unfinished_ledger_publication(vault, set(), except_batch_id=current_batch_id,
                                            operations=operations)
    records = {key: value for key, (value, _raw) in _ledger_snapshot(vault).items()}
    for operation in operations:
        try:
            record = LEDGER.decode_record(operation["content"], PurePosixPath(operation["path"]).stem)
        except (ValueError, TypeError) as exc:
            raise BatchError(f"invalid ledger operation: {exc}") from exc
        raw_before = (original_preimages or {}).get(operation["path"], ...)
        prior = records.get(record["id"])
        if raw_before is not ...:
            prior = None
            if raw_before is not None:
                try:
                    prior = LEDGER.decode_record(raw_before, record["id"], check_source_identity=False)
                except (ValueError, TypeError) as exc:
                    # Rollback never decodes: it restores these exact bytes.
                    raise BatchError(f"journal ledger preimage is invalid: {exc}; roll the batch back") from exc
        if prior is not None:
            if record["kind"] in {"asset", "observation", "baseline"}:
                merged = LEDGER.merge_record(prior, record)
                if merged != record:
                    raise BatchError("ledger update must preserve existing fields and unknown extensions")
            if record["kind"] == "observation" and LEDGER._observation_material(prior) != LEDGER._observation_material(record):
                raise BatchError("observation immutable identity material cannot change")
            # A source's locator and content cannot change under its ID: the record was validated
            # against source_identity(locator, contentHash) above, so any change needs a new ID.
            if record["kind"] == "asset" and prior["rootId"] != record["rootId"]:
                raise BatchError("asset root identity cannot change")
            if record["kind"] == "baseline":
                old_history = prior["history"]
                history = record["history"]
                if history[:len(old_history)] != old_history:
                    raise BatchError("baseline history must retain its existing prefix")
                added = history[len(old_history):]
            else:
                added = []
        else:
            added = record.get("history", []) if record["kind"] == "baseline" else []
        if record["kind"] == "observation":
            asset = records.get(record["assetId"])
            if asset is None or asset["kind"] != "asset" or asset["rootId"] != record["rootId"]:
                raise BatchError("observation requires its matching durable asset")
            if (check_current_asset_locator and prior is None
                    and asset["locator"] != record["locator"]):
                raise BatchError("new observation locator must match the asset at publication")
            if not publication and record["assetId"] not in records:
                raise BatchError("observation asset must precede it in the approved ledger batch")
            source = records.get(record["sourceId"])
            if source is None or source["kind"] != "source" or source["contentHash"] != record["contentHash"]:
                raise BatchError("observation requires its matching durable source digest")
            if not publication and record["sourceId"] not in records:
                raise BatchError("observation source must precede it in the approved ledger batch")
            expected_locator = "local:" + record["rootId"] + "/" + "/".join(quote(part, safe="-._~") for part in record["locator"].split("/"))
            source_id = LEDGER.make_source_digest(source["locator"], source["contentHash"])["id"]
            if (source["locator"] != expected_locator or source_id != source["id"]
                    or source["contentHash"] != record["contentHash"]):
                raise BatchError("observation source identity, locator, or content does not match its asset")
        if record["kind"] == "asset" and prior is not None and prior["rootId"] != record["rootId"]:
            raise BatchError("asset root identity cannot change")
        if record["kind"] == "baseline":
            asset = records.get(record["assetId"])
            if asset is None or asset["kind"] != "asset":
                raise BatchError("baseline requires its matching durable asset")
            for entry in record["history"]:
                observation = records.get(entry["observationId"])
                if (observation is None or observation["kind"] != "observation"
                        or observation["assetId"] != record["assetId"]):
                    raise BatchError("baseline entry requires its matching observation")
                source = records.get(entry["sourceId"])
                if source is None or source["kind"] != "source" or observation["sourceId"] != entry["sourceId"]:
                    raise BatchError("baseline entry source does not match its observation")
                source_id = LEDGER.make_source_digest(source["locator"], source["contentHash"])["id"]
                expected_locator = "local:" + observation["rootId"] + "/" + "/".join(quote(part, safe="-._~") for part in observation["locator"].split("/"))
                if (source_id != source["id"] or source["locator"] != expected_locator
                        or observation["contentHash"] != source["contentHash"]
                        or entry["contentHash"] != source["contentHash"]):
                    raise BatchError("baseline entry source identity, locator, or content hash is inconsistent")
                if observation["rootId"] != asset["rootId"]:
                    raise BatchError("baseline observation asset/root identity mismatch")
            if history_starts is not None:
                start = history_starts.get(operation["path"])
                if start is None or start > len(record["history"]):
                    raise BatchError("invalid baseline history boundary in batch receipt")
                added = record["history"][start:]
            for entry in added or record["history"][-1:]:
                _page_batch_evidence(vault, entry["pageBatchId"], record["page"],
                                     entry["pageHash"].removeprefix("sha256:"), entry["outcome"])
        records[record["id"]] = record


def _batches_path(vault: Path) -> Path:
    """Batch journals live in the lifecycle directory of the vault's state layout (``.vault-meta`` or external)."""
    resolved = LIFECYCLE.state_layout(vault)
    return (resolved.lifecycle if resolved is not None else vault / ".vault-meta/lifecycle") / "batches"


def _journal_dir(vault: Path, create: bool) -> Path:
    path = _batches_path(vault)
    fd = LIFECYCLE.secure_dir(path, create=create)
    os.close(fd)
    return path


# What `atomic_json` names the file it renames into place.
TEMPORARY_NAME = re.compile(r"\.state-[1-9][0-9]*-[0-9a-f]{16}")


def _private_file(info: os.stat_result) -> bool:
    """A file as `atomic_json` leaves one: regular, single-linked, this user's and mode 0600."""
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600)


def _locked(vault: Path):
    class Lock:
        def __enter__(self):
            if LIFECYCLE.scope_not_ignored(vault, "lifecycle"):
                raise BatchError("batch journal state is not safely Git-excluded; check doctor diagnostics")
            directory = _journal_dir(vault, True)
            parent = LIFECYCLE.secure_dir(directory)
            try:
                self.fd = os.open("writer.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=parent)
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX)
                    if _batches_path(vault) != directory:  # a sync.owner switch moved the state while this waited
                        raise BatchError(LIFECYCLE.SWITCHED)
                    # Only the lock holder calls atomic_json here. A hard exit
                    # before rename leaves an unpublished temp, never a journal.
                    for name in os.listdir(parent):
                        if not TEMPORARY_NAME.fullmatch(name):
                            continue
                        if not _private_file(os.stat(name, dir_fd=parent, follow_symlinks=False)):
                            raise BatchError("unsafe unpublished batch journal temporary file")
                        os.unlink(name, dir_fd=parent)
                except BaseException:
                    os.close(self.fd)
                    raise
            finally:
                os.close(parent)
            return self

        def __exit__(self, *_):
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
    return Lock()


def _receipt(journal: dict) -> dict:
    """Retain publication evidence, not the bundle, CLI selection or rollback bytes."""
    receipt = {key: journal[key] for key in ("batchId", "vault", "authority", "config", "planHash", "phase")}
    receipt.update(version=2, entries=[])
    if "cliPlanHash" in journal:
        receipt["cliPlanHash"] = journal["cliPlanHash"]
    for entry in journal["entries"]:
        item = {key: entry[key] for key in ("path", "beforeHash", "afterHash", "state")}
        if journal["authority"] == "wiki-ledger" and journal["phase"] == "complete":
            op = journal["bundle"]["operations"][entry["index"]]
            if LEDGER.parse_record(op["content"])["kind"] == "baseline":
                # Only this suffix was approved by this batch. Older history can
                # reference page versions that are no longer current.
                before = entry["beforeContent"]
                item["historyStart"] = len(LEDGER.parse_record(base64.b64decode(before))["history"]) if before else 0
        receipt["entries"].append(item)
    receipt["receiptHash"] = sha(canonical_json(receipt))
    return receipt


def _validate_receipt(data: dict) -> None:
    def digest(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)

    body = {key: value for key, value in data.items() if key != "receiptHash"}
    if data.get("receiptHash") != sha(canonical_json(body)):
        raise BatchError("batch receipt checksum does not verify")
    keys = {"version", "batchId", "vault", "authority", "config", "planHash", "phase", "entries"}
    if "cliPlanHash" in body:
        keys.add("cliPlanHash")
        if not digest(body["cliPlanHash"]):
            raise BatchError("invalid CLI receipt hash")
    if (set(body) != keys or not digest(body["planHash"]) or body["authority"] not in AUTHORITIES
            or body["phase"] not in {"complete", "rolled-back"}
            or not isinstance(body["entries"], list) or not body["entries"]):
        raise BatchError("invalid terminal batch receipt")
    config = body["config"]
    if (not isinstance(config, dict) or set(config) != {"path", "sha256"}
            or not isinstance(config["path"], str) or not Path(config["path"]).is_absolute()
            or (config["sha256"] is not None and not digest(config["sha256"]))):
        raise BatchError("invalid batch receipt config")
    states = {"published"} if body["phase"] == "complete" else {"pending", "rolled-back"}
    for entry in body["entries"]:
        fields = {"path", "beforeHash", "afterHash", "state"}
        if "historyStart" in entry:
            fields.add("historyStart")
            if (body["authority"] != "wiki-ledger" or body["phase"] != "complete"
                    or type(entry["historyStart"]) is not int or entry["historyStart"] < 0):
                raise BatchError("invalid batch receipt history boundary")
        if (set(entry) != fields or entry["state"] not in states or not digest(entry["afterHash"])
                or (entry["beforeHash"] is not None and not digest(entry["beforeHash"]))):
            raise BatchError("invalid batch receipt entry")
    _validate_paths([{"path": e["path"], "expectedHash": e["beforeHash"]} for e in body["entries"]],
                    body["authority"])


def _save_journal(vault: Path, journal: dict) -> None:
    data = _receipt(journal) if journal["phase"] in {"complete", "rolled-back"} else journal
    LIFECYCLE.atomic_json(_journal_dir(vault, True) / f"{journal['batchId']}.json", data)


def _load_journal(vault: Path, batch_id: str) -> dict:
    try:
        uuid.UUID(batch_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise BatchError("invalid batch ID") from exc
    parent = LIFECYCLE.secure_dir(_journal_dir(vault, False))
    try:
        fd = os.open(f"{batch_id}.json", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise BatchError("batch journal is not a regular file")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = -1
                data = json.load(stream)
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, ValueError) as exc:
        raise BatchError(f"cannot read batch journal safely: {exc}") from exc
    finally:
        os.close(parent)
    if (not isinstance(data, dict) or data.get("version") not in (1, 2)
            or data.get("vault") != str(vault.resolve(strict=True)) or data.get("batchId") != batch_id):
        raise BatchError("batch journal has an incompatible vault boundary")
    try:
        if data["version"] == 2:
            _validate_receipt(data)
            return data
        bundle = validate_bundle(data["bundle"])
        # Version-1 journals predate Unicode identity checks; validate their boundary
        # without applying newer collision policy to retained recovery evidence.
        for op in bundle["operations"]:
            raw = op["path"]
            rel = PurePosixPath(raw)
            if rel.is_absolute() or "\\" in raw or not raw or rel.as_posix() != raw:
                raise BatchError("destination must be a canonical vault-relative POSIX path")
            _authority_path(data["authority"], rel)
        entries = data["entries"]
        if len(entries) != len(bundle["operations"]):
            raise BatchError("journal operation count does not match bundle")
        if data["authority"] not in AUTHORITIES:
            raise BatchError("journal authority is invalid")
        if data.get("phase") not in {"approved", "recorded", "finalizing", "complete", "rollback-conflict", "rolled-back"}:
            raise BatchError("journal phase is invalid")
        for index, (op, entry) in enumerate(zip(bundle["operations"], entries)):
            if type(entry.get("index")) is not int or entry["index"] != index:
                raise BatchError("journal operation indexes do not match approved bundle order")
            content = op["content"].encode("utf-8")
            before = base64.b64decode(entry["beforeContent"]) if entry["beforeContent"] is not None else None
            if (entry["path"] != op["path"] or entry["afterHash"] != sha(content)
                    or entry["beforeHash"] != op["expectedHash"]):
                raise BatchError("journal operation content does not verify")
            if (sha(before) if before is not None else None) != entry["beforeHash"]:
                raise BatchError("journal preimage does not verify")
            if entry["state"] not in {"pending", "publishing", "published", "rolled-back"}:
                raise BatchError("journal operation state is invalid")
            if type(entry["captured"]) is not bool or type(entry["recorded"]) is not bool:
                raise BatchError("journal lifecycle progress is invalid")
        plan = {"version": 1, "vault": data["vault"], "config": data["config"],
                "authority": data["authority"], "bundle": bundle,
                "contentHash": sha(canonical_json(bundle["operations"]))}
        if sha(canonical_json(plan)) != data["planHash"]:
            raise BatchError("journal approval hash does not verify")
    except (KeyError, TypeError, ValueError) as exc:
        raise BatchError(f"batch journal is malformed: {exc}") from exc
    if "cliBinding" in data:
        if (not isinstance(data.get("cliBinding"), dict)
                or data["cliBinding"].get("ledgerPlanHash") != data["planHash"]
                or data.get("cliPlanHash") != sha(canonical_json(data["cliBinding"]))):
            raise BatchError("journal CLI approval binding does not verify")
    return data


def completed_cli_replay(vault: Path, cli_plan_hash: str, stable_binding: dict,
                         config: Path) -> dict | None:
    vault = Path(vault).resolve(strict=True)
    directory = _batches_path(vault)
    try:
        dir_fd = LIFECYCLE.secure_dir(directory, create=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise BatchError(f"batch history is unsafe: {exc}") from exc
    try:
        for name in os.listdir(dir_fd):
            if name == "writer.lock":
                continue
            if not name.endswith(".json"):
                raise BatchError("batch history contains an unrecognized entry")
            try:
                journal = _load_journal(vault, name[:-5])
            except (OSError, ValueError, TypeError, BatchError) as exc:
                raise BatchError(f"batch history is incomplete or unsafe at {name}: {exc}") from exc
            if journal["phase"] != "complete" or journal.get("cliPlanHash") != cli_plan_hash:
                continue
            binding = {**stable_binding, "ledgerPlanHash": journal["planHash"]}
            if sha(canonical_json(binding)) != cli_plan_hash:
                continue
            _require_approved_config(journal, config)
            _verify_completed(vault, journal)
            return {"batchId": journal["batchId"], "planHash": cli_plan_hash,
                    "phase": "complete", "noop": True}
        return None
    finally:
        os.close(dir_fd)


def _ledger_dependency_ids(vault: Path, operations: list[dict], seeds: set[str] | None = None) -> set[str]:
    records = {key: value for key, (value, _raw) in _ledger_snapshot(vault).items()}
    ids = set(seeds or ())
    for operation in operations:
        try:
            record = LEDGER.parse_record(operation["content"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BatchError(f"cannot determine ledger batch dependencies: {exc}") from exc
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            raise BatchError("cannot determine ledger batch dependencies")
        ids.add(record["id"])
        records[record["id"]] = record
    changed = True
    while changed:
        before = len(ids)
        for record in records.values():
            kind = record.get("kind")
            if kind == "observation":
                if (record.get("id") in ids or record.get("assetId") in ids
                        or record.get("sourceId") in ids):
                    ids.update((record.get("id"), record.get("assetId"), record.get("sourceId")))
            elif kind == "baseline":
                history = record.get("history", [])
                related = {record.get("id"), record.get("assetId")}
                for entry in history if isinstance(history, list) else ():
                    if isinstance(entry, dict):
                        related.update((entry.get("observationId"), entry.get("sourceId")))
                if ids & related:
                    ids.update(related)
        ids.discard(None)
        changed = len(ids) != before
    return ids


def ensure_no_unfinished_ledger_publication(vault: Path, record_ids: set[str],
                                            *, except_batch_id: str | None = None,
                                            operations: list[dict] | None = None) -> None:
    vault = Path(vault).resolve(strict=True)
    record_ids = _ledger_dependency_ids(vault, operations or [], record_ids)
    directory = _batches_path(vault)
    try:
        dir_fd = LIFECYCLE.secure_dir(directory, create=False)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise BatchError(f"batch history is unsafe: {exc}") from exc
    try:
        names = os.listdir(dir_fd)
        for name in names:
            if name == "writer.lock":
                continue
            if not name.endswith(".json"):
                raise BatchError("batch history contains an unrecognized entry")
            try:
                journal = _load_journal(vault, name[:-5])
            except (OSError, ValueError, TypeError, BatchError) as exc:
                raise BatchError(f"batch history is incomplete or unsafe at {name}: {exc}") from exc
            if (journal["authority"] != "wiki-ledger" or journal["phase"] in {"complete", "rolled-back"}
                    or journal["batchId"] == except_batch_id):
                continue
            try:
                touched = _ledger_dependency_ids(vault, journal["bundle"]["operations"])
            except BatchError as exc:
                raise BatchError(f"unfinished wiki-ledger batch {journal['batchId']}: {exc}; "
                                 "recover or roll it back first") from exc
            if touched & record_ids:
                raise BatchError("a relevant wiki-ledger batch is unfinished; recover or roll it back first")
    finally:
        os.close(dir_fd)


def source_capture_history(vault: Path) -> list[dict[str, Any]]:
    """Read retained source-capture publication journals without creating state.

    Any unsafe, malformed, or unrecognized journal entry makes the history
    unusable as publication evidence and fails closed. A missing journal
    namespace is an empty history, not an instruction to create one.
    """
    vault = Path(vault).resolve(strict=True)
    directory = _batches_path(vault)
    try:
        dir_fd = LIFECYCLE.secure_dir(directory, create=False)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise BatchError(f"cannot inspect batch history safely: {exc}") from exc
    lock_fd = None
    try:
        names = os.listdir(dir_fd)
        if not names:
            return []
        if any(name != "writer.lock" and not name.endswith(".json") for name in names):
            raise BatchError("batch history contains an unrecognized entry")
        if "writer.lock" in names:
            lock_info = os.stat("writer.lock", dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(lock_info.st_mode):
                raise BatchError("batch history lock is unsafe")
            lock_fd = os.open("writer.lock", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
        elif any(name.endswith(".json") for name in names):
            raise BatchError("batch history journals have no safe lock")

        history = []
        for name in sorted(names):
            if name == "writer.lock":
                continue
            stem = name[:-5]
            try:
                if str(uuid.UUID(stem)) != stem:
                    raise ValueError("noncanonical batch ID")
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise BatchError("batch journal is not a regular file")
                journal = _load_journal(vault, stem)
            except (OSError, ValueError, TypeError, AttributeError, BatchError) as exc:
                raise BatchError(f"batch history is incomplete or unsafe at {name}: {exc}") from exc
            if journal["authority"] == "source-capture":
                history.append({
                    "batchId": journal["batchId"],
                    "phase": journal["phase"],
                    "targets": {entry["path"]: entry["afterHash"] for entry in journal["entries"]},
                    "states": {entry["path"]: entry["state"] for entry in journal["entries"]},
                })
        return history
    finally:
        if lock_fd is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        os.close(dir_fd)


def _approval_plan(vault: Path, bundle: dict, config: Path, authority: str) -> dict:
    require_valid_config(config)
    require_state_agreement(vault, config)
    vault = Path(vault).resolve(strict=True)
    bundle = validate_bundle(bundle)
    if authority not in AUTHORITIES:
        raise BatchError("unknown batch authority")
    operations = bundle["operations"]
    _validate_paths(operations, authority)
    for op in operations:
        _validate_draft(vault, op, authority)
    if authority == "wiki-ledger":
        _validate_ledger_operations(vault, operations)
    return {"version": 1, "vault": str(vault), "config": config_identity(config),
            "authority": authority, "bundle": bundle,
            "contentHash": sha(canonical_json(operations))}


def _plan(vault: Path, bundle: dict, config: Path, authority: str) -> dict:
    plan = _approval_plan(vault, bundle, config, authority)
    vault = Path(vault).resolve(strict=True)
    operations = bundle["operations"]
    preimages = []
    for op in operations:
        path, parent, name = _target(vault, op["path"], authority, allow_missing=True)
        try:
            current = _read_at(parent, name) if parent is not None else None
        finally:
            if parent is not None:
                os.close(parent)
        actual = sha(current) if current is not None else None
        if actual != op["expectedHash"]:
            if _withdrawn(current):  # its hash is what unlocks the diff and the write
                raise BatchError(f"target precondition mismatch for {op['path']}: expected {op['expectedHash']}; the page is withdrawn from retrieval")
            raise BatchError(f"target precondition mismatch for {op['path']}: expected {op['expectedHash']}, found {actual}")
        preimages.append(current)
    return {"plan": plan, "planHash": sha(canonical_json(plan)), "preimages": preimages}


def inspect(vault: Path, bundle: dict, config: Path, authority: str = "wiki-page") -> dict:
    planned = _plan(vault, bundle, config, authority)
    result = {"plan": planned["plan"], "planHash": planned["planHash"],
              "targets": [op["path"] for op in planned["plan"]["bundle"]["operations"]],
              "authority": authority}
    if authority == "source-capture":
        # Captures are verbatim, user-selected sources: warn, never refuse. The
        # warnings are review output only and are not part of the plan hash.
        warnings = [message for op in planned["plan"]["bundle"]["operations"]
                    if (message := SECRETS.advisory_for_content(op["path"], op["content"]))]
        if warnings:
            result["warnings"] = warnings
    return result


def _withdrawn(content: bytes | None) -> bool:
    return content is not None and not retrieval_policy.readable(content.decode("utf-8", errors="replace"))


def review(vault: Path, bundle: dict, config: Path, authority: str = "wiki-page") -> dict:
    """Bounded review summary for the MCP inspect tool: the same plan hash as inspect(), without echoing the bundle."""
    planned = _plan(vault, bundle, config, authority)
    operations = []
    for op, before in zip(planned["plan"]["bundle"]["operations"], planned["preimages"]):
        after = op["content"].encode("utf-8")
        old = before.decode("utf-8", errors="replace").splitlines(keepends=True) if before is not None else []
        diff = "".join(difflib.unified_diff(old, op["content"].splitlines(keepends=True),
                                            f"a/{op['path']}" if before is not None else "/dev/null", f"b/{op['path']}", n=2))
        withdrawn = _withdrawn(before)
        if withdrawn:
            diff = ""  # it would quote the withdrawn page
        operations.append({
            "path": op["path"],
            "operation": "create" if before is None else "no-change" if before == after else "update",
            "beforeBytes": len(before) if before is not None else None, "afterBytes": len(after),
            "beforeHash": op["expectedHash"], "afterHash": sha(after),
            "validation": "passed",  # _plan refuses (raises) on a failed path, OKF or secret check
            "diff": diff[:REVIEW_DIFF_CHARS], "diffTruncated": withdrawn or len(diff) > REVIEW_DIFF_CHARS,
            **({"withdrawn": True} if withdrawn else {})})
    return {"planHash": planned["planHash"], "authority": authority,
            "targets": [item["path"] for item in operations], "operations": operations}


def rollback_started(journal: dict) -> bool:
    """Recovery refuses a batch whose rollback has started; that one can only be rolled back."""
    return journal["phase"] == "rollback-conflict" or any(entry["state"] == "rolled-back" for entry in journal["entries"])


def batch_status(vault: Path, limit: int = 20) -> dict:
    """Read-only list of unfinished journals for doctor; never creates state or takes the writer lock."""
    vault = Path(vault).resolve(strict=True)
    try:
        dir_fd = LIFECYCLE.secure_dir(_batches_path(vault), create=False)
    except FileNotFoundError:
        return {"unfinished": [], "unfinishedCount": 0, "unreadable": 0}
    try:
        unfinished, unreadable = [], 0
        for name in sorted(os.listdir(dir_fd)):
            if name == "writer.lock":
                continue
            # An unpublished temporary is never a journal: one is saved before its batch writes anything, and the
            # next writer removes what an interrupted save left.
            if TEMPORARY_NAME.fullmatch(name):
                try:
                    if _private_file(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
                        continue
                except FileNotFoundError:
                    continue  # renamed into place or removed since the listing
            try:
                journal = _load_journal(vault, name[:-5]) if name.endswith(".json") else None
            except (OSError, ValueError, TypeError, BatchError):
                journal = None
            if journal is None:
                unreadable += 1
            elif journal["phase"] not in {"complete", "rolled-back"}:
                unfinished.append({"batchId": journal["batchId"], "planHash": journal["planHash"], "phase": journal["phase"],
                                   "authority": journal["authority"], "cliOnly": journal["authority"] != "wiki-page",
                                   "paths": [e["path"] for e in journal["entries"]][:limit]})
        return {"unfinished": unfinished[:limit], "unfinishedCount": len(unfinished), "unreadable": unreadable}
    finally:
        os.close(dir_fd)


def batch_for_plan(vault: Path, plan_hash: str, *, field: str = "planHash", authority: str = "wiki-page",
                   terminal: tuple[str, ...] = ("complete",)) -> str:
    """Batch ID of the unique unfinished journal of `authority` for an approved plan hash (else its completed one), for MCP recovery.

    `field` names the journal key holding the hash: `planHash`, or `cliPlanHash` for the CLI approval hash of
    a batch applied with a CLI binding (`okf-upgrade`). `terminal` lists the finished phases to fall back to, in order.
    """
    vault = Path(vault).resolve(strict=True)
    try:
        dir_fd = LIFECYCLE.secure_dir(_batches_path(vault), create=False)
    except OSError as exc:
        raise BatchError("no batch journal exists for this plan hash") from exc
    try:
        names = sorted(name for name in os.listdir(dir_fd) if name.endswith(".json"))
    finally:
        os.close(dir_fd)
    matches = []
    for name in names:
        try:
            journal = _load_journal(vault, name[:-5])
        except (OSError, ValueError, TypeError, BatchError):
            continue
        if journal.get(field) == plan_hash and journal["authority"] == authority:
            matches.append(journal)
    unfinished = [item for item in matches if item["phase"] not in {"complete", "rolled-back"}]
    if len(unfinished) > 1:
        raise BatchError("several unfinished batches share this plan hash; recover one by batchId")
    chosen = unfinished or [item for phase in terminal for item in matches if item["phase"] == phase][:1]
    if not chosen:
        raise BatchError("no recoverable batch journal exists for this plan hash")
    return chosen[0]["batchId"]


def _open_stage(parent: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise BatchError("batch staging directory is unsafe")
    return fd


def _require_private_stage_acl(stage: int) -> None:
    if sys.platform != "darwin":
        return
    # Darwin sys/acl.h: ACL_TYPE_EXTENDED=0x100, ACL_FIRST_ENTRY=0.
    # acl_get_fd_np uses filesec_get_property; a missing ACL yields ENOENT.
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        get_acl = libc.acl_get_fd_np
        get_acl.argtypes = [ctypes.c_int, ctypes.c_int]
        get_acl.restype = ctypes.c_void_p
        get_entry = libc.acl_get_entry
        get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        get_entry.restype = ctypes.c_int
        free_acl = libc.acl_free
        free_acl.argtypes = [ctypes.c_void_p]
        free_acl.restype = ctypes.c_int
        ctypes.set_errno(0)
        acl = get_acl(stage, 0x100)
        if not acl:
            error = ctypes.get_errno()
            if error == errno.ENOENT:
                return
            raise BatchError(f"cannot inspect batch staging ACL (errno {error})")
        try:
            entry = ctypes.c_void_p()
            if get_entry(acl, 0, ctypes.byref(entry)) == 0:
                raise BatchError("batch staging directory has an extended ACL")
            # Darwin reports EINVAL for an empty ACL as well as invalid input;
            # refuse rather than guessing which occurred.
            raise BatchError(f"cannot inspect batch staging ACL entry (errno {ctypes.get_errno()})")
        finally:
            free_acl(acl)
    except (OSError, AttributeError) as exc:
        raise BatchError(f"cannot inspect batch staging ACL: {exc}") from exc


def _remove_stage(parent: int, name: str, stage: int) -> None:
    # Never remove an unexpected entry or a directory substituted at the public name.
    if set(os.listdir(stage)) - {"content"}:
        raise BatchError("batch staging directory contains unexpected entries")
    try:
        os.unlink("content", dir_fd=stage)
    except FileNotFoundError:
        pass
    os.fsync(stage)
    info = os.fstat(stage)
    public = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (info.st_dev, info.st_ino) != (public.st_dev, public.st_ino):
        raise BatchError("batch staging directory was replaced")
    os.rmdir(name, dir_fd=parent)
    os.fsync(parent)


@contextlib.contextmanager
def _private_stage(parent: int, batch_id: str):
    name = f".batch-stage-{batch_id}-{uuid.uuid4().hex}"
    os.mkdir(name, 0o700, dir_fd=parent)
    stage = _open_stage(parent, name)
    try:
        _require_private_stage_acl(stage)
        yield stage
    finally:
        try:
            _remove_stage(parent, name, stage)
        finally:
            os.close(stage)


def _remove_batch_temps(vault: Path, journal: dict) -> None:
    """Delete this batch's interrupted `.batch-<id>-<hex>.tmp` publication copies from its target directories.

    Only exact batch-ID matches are removed, through no-follow directory descriptors; a symlink with such a name is
    unlinked itself, never followed. The caller holds the writer lock, so no live publication owns these names.
    """
    pattern = re.compile(rf"\.batch-{re.escape(journal['batchId'])}-[0-9a-f]{{32}}\.tmp")
    stage_pattern = re.compile(rf"\.batch-stage-{re.escape(journal['batchId'])}-[0-9a-f]{{32}}")
    for entry in journal["entries"]:
        _, parent, _ = _target(vault, entry["path"], journal["authority"], allow_missing=True)
        if parent is None:
            continue
        try:
            for name in os.listdir(parent):
                if pattern.fullmatch(name) and not stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=parent)
                elif stage_pattern.fullmatch(name):
                    stage = _open_stage(parent, name)
                    try:
                        _remove_stage(parent, name, stage)
                    finally:
                        os.close(stage)
        finally:
            os.close(parent)


def _require_approved_config(journal: dict, selected: Path | None = None) -> Path:
    approved = journal.get("config")
    if not isinstance(approved, dict) or not isinstance(approved.get("path"), str):
        raise BatchError("batch journal has no valid approved configuration identity")
    config = Path(selected) if selected is not None else Path(approved["path"])
    if config_identity(config) != approved:
        raise BatchError("selected integration config identity changed since batch approval")
    return config.expanduser().absolute()


def _retrieval_refresh_enabled(config: Path) -> bool:
    value, error = CONFIG.load_config(config.expanduser().absolute())
    if error:
        raise BatchError("invalid selected integration config: " + error)
    features = (value or {}).get("features") or {}
    return features.get("retrievalRefresh") is not False


def _call_lifecycle(vault: Path, path: Path, batch_id: str, action: str,
                    config: Path | None = None, expected_config: dict | None = None) -> None:
    owner = f"batch-{batch_id}"
    if action in ("capture", "record"):
        # In process (same functions `wiki_lifecycle.py capture|record` runs): two subprocesses per page made large
        # batches slow. The messages it would have printed are kept in the failure text.
        args = argparse.Namespace(vault=str(vault), cwd=str(vault), path=str(path), owner=owner, tool="batch",
                                  validator=str(MIDDLEWARE / "validate.py"))
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                (LIFECYCLE.capture if action == "capture" else LIFECYCLE.record)(args)
        except (LIFECYCLE.LifecycleError, OSError, subprocess.SubprocessError) as exc:
            raise BatchError("lifecycle " + action + " failed: "
                             + (out.getvalue() + err.getvalue() + f"wiki lifecycle: {exc}").strip()) from exc
        return
    command = ["finalize", "--vault", str(vault), "--middleware", str(MIDDLEWARE), "--owner", owner]
    if config is not None:
        if expected_config is not None and config_identity(config) != expected_config:
            raise BatchError("selected integration config identity changed before lifecycle finalization")
        if _retrieval_refresh_enabled(config):
            command.extend(("--retrieval-script", str(BM25_SCRIPT)))
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("wiki_lifecycle.py")), *command], text=True, capture_output=True)
    if result.returncode:
        raise BatchError("lifecycle " + action + " failed: " + (result.stdout + result.stderr).strip())


def _preflight_recovery(vault: Path, journal: dict) -> None:
    """Reject every known target conflict before recovery starts mutating."""
    authority = journal["authority"]
    for entry in journal["entries"]:
        path, parent, name = _target(vault, entry["path"], authority, allow_missing=True)
        try:
            current = _read_at(parent, name) if parent is not None else None
        finally:
            if parent is not None:
                os.close(parent)
        actual = sha(current) if current is not None else None
        if entry["state"] == "pending":
            allowed = {entry["beforeHash"]}
        elif entry["state"] == "publishing":
            # The process may have stopped on either side of the atomic replace.
            allowed = {entry["beforeHash"], entry["afterHash"]}
        elif entry["state"] == "published":
            allowed = {entry["afterHash"]}
        else:
            raise BatchError(f"recovery preflight refuses operation state {entry['state']}: {entry['path']}")
        if actual not in allowed:
            raise BatchError(f"recovery preflight conflict at {entry['path']}; preserving current bytes")


def _verify_completed(vault: Path, journal: dict) -> None:
    """Rebuild the approved operations only from exact, verified postimages."""
    operations = []
    for entry in journal["entries"]:
        path, parent, name = _target(vault, entry["path"], journal["authority"], allow_missing=True)
        try:
            current = _read_at(parent, name) if parent is not None else None
        finally:
            if parent is not None:
                os.close(parent)
        if (sha(current) if current is not None else None) != entry["afterHash"]:
            raise BatchError(f"completed batch target drifted; preserving current bytes: {entry['path']}")
        operations.append({"path": entry["path"], "expectedHash": entry["beforeHash"],
                           "content": current.decode("utf-8")})
    plan = {"version": 1, "vault": journal["vault"], "config": journal["config"],
            "authority": journal["authority"], "bundle": {"version": 1, "operations": operations},
            "contentHash": sha(canonical_json(operations))}
    if sha(canonical_json(plan)) != journal["planHash"]:
        raise BatchError("completed batch approval hash does not verify")
    if journal["authority"] == "wiki-ledger":
        starts = ({e["path"]: e["historyStart"] for e in journal["entries"] if "historyStart" in e}
                  if journal["version"] == 2 else None)
        _validate_ledger_operations(vault, operations, history_starts=starts,
                                    original_preimages=_journal_preimages(journal) if starts is None else None,
                                    check_current_asset_locator=False)


def _clean_record_acknowledged(vault: Path, journal: dict, entry: dict) -> bool:
    """Recognize verified no-op or rolled-back bytes after clean owner settlement."""
    original_noop = entry["state"] == "published" and entry["beforeHash"] == entry["afterHash"]
    restored_preimage = entry["state"] == "rolled-back"
    if not (original_noop or restored_preimage):
        return False
    path, parent, name = _target(vault, entry["path"], journal["authority"], allow_missing=True)
    try:
        current = _read_at(parent, name) if parent is not None else None
    finally:
        if parent is not None:
            os.close(parent)
    if (sha(current) if current is not None else None) != entry["beforeHash"]:
        return False
    life, state_path, lock_path = LIFECYCLE.layout(vault, False)
    if not state_path.is_file() or state_path.is_symlink():
        return False
    owner = f"batch-{journal['batchId']}"
    with LIFECYCLE.locked(lock_path):
        state = LIFECYCLE.load_state(state_path, vault)
        key = str(path)
        if key in state["pending"]:
            return False
        for pending in state["pending"].values():
            captures = pending["captures"]
            if any(candidate != owner for candidate in captures):
                return False
    return True


def _record_lifecycle(vault: Path, journal: dict, entry: dict) -> None:
    try:
        _call_lifecycle(vault, vault / entry["path"], journal["batchId"], "record")
    except BatchError as exc:
        if ("postwrite result has no matching owner capture" not in str(exc)
                or not _clean_record_acknowledged(vault, journal, entry)):
            raise
    entry["recorded"] = True
    _save_journal(vault, journal)


def _prepare_lifecycle(vault: Path, journal: dict, config: Path) -> None:
    if journal["authority"] not in PAGE_AUTHORITIES:
        return
    for i, entry in enumerate(journal["entries"]):
        _require_approved_config(journal, config)
        if not entry["captured"]:
            _call_lifecycle(vault, vault / entry["path"], journal["batchId"], "capture")
            entry["captured"] = True
            _save_journal(vault, journal)


def _publish_entries(vault: Path, journal: dict, selected_config: Path | None = None) -> None:
    authority = journal["authority"]
    config = _require_approved_config(journal, selected_config)
    _prepare_lifecycle(vault, journal, config)
    for entry in journal["entries"]:
        _require_approved_config(journal, config)
        if authority == "wiki-ledger":
            _validate_ledger_operations(vault, [journal["bundle"]["operations"][entry["index"]]],
                                        publication=True,
                                        original_preimages={entry["path"]: base64.b64decode(entry["beforeContent"]) if entry["beforeContent"] is not None else None},
                                        current_batch_id=journal["batchId"])
        if entry["state"] == "published":
            path, parent, name = _target(vault, entry["path"], authority, allow_missing=True)
            try:
                current = _read_at(parent, name) if parent is not None else None
            finally:
                if parent is not None:
                    os.close(parent)
            if (sha(current) if current is not None else None) != entry["afterHash"]:
                raise BatchError(f"published target drifted; preserving current bytes: {entry['path']}")
            continue
        path, parent, name = _target(vault, entry["path"], authority, create_dirs=True)
        try:
            current = _read_at(parent, name)
            current_hash = sha(current) if current is not None else None
            # The root index is a generated-index path: its write is journaled like sync.py's, so a later sync owns it.
            owned_index = authority == "okf-upgrade" and entry["path"] == ROOT_INDEX
            if current_hash == entry["afterHash"]:
                # A prior replace may have stopped before its directory sync.
                os.fsync(parent)
                if owned_index and entry["state"] == "publishing":
                    # Stopped after the replace but before the ownership record. "publishing" is only saved after the
                    # preimage was validated, so the bytes are this batch's; the baseline flag is not kept, and an
                    # earlier entry for the same preimage keeps its origin.
                    OWNERSHIP.record_sync(vault, entry["path"], entry["beforeHash"], current, baseline_clean=False)
                entry["state"] = "published"
                _save_journal(vault, journal)
                continue
            if current_hash != entry["beforeHash"]:
                raise BatchError(f"target differs from approved preimage/result; preserving concurrent edit: {entry['path']}")
            if owned_index:
                # Same rule as sync.py: dirty preimage bytes must be owned (journaled) or equal to the committed ones.
                index_before, index_clean = OWNERSHIP.validate_before_sync(vault, entry["path"], current)
            with _private_stage(parent, journal["batchId"]) as stage:
                temp_name = "content"
                fd = os.open(temp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600 if current is not None else 0o666, dir_fd=stage)
                identity = os.fstat(fd)
                try:
                    mode = stat.S_IMODE(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode) if current is not None else None
                    with os.fdopen(fd, "wb") as stream:
                        fd = -1
                        stream.write(journal["bundle"]["operations"][entry["index"]]["content"].encode("utf-8"))
                        stream.flush()
                        if mode is not None:
                            os.fchmod(stream.fileno(), mode)
                        os.fsync(stream.fileno())
                    os.fsync(stage)
                    latest = _read_at(parent, name)
                    if (sha(latest) if latest is not None else None) != entry["beforeHash"]:
                        raise BatchError(f"target changed immediately before publication: {entry['path']}")
                    tmp_stat = os.stat(temp_name, dir_fd=stage, follow_symlinks=False)
                    if (tmp_stat.st_dev, tmp_stat.st_ino) != (identity.st_dev, identity.st_ino):
                        raise BatchError("prepared operation file was replaced")
                    if not LIFECYCLE.same_public_parent(path.parent, parent):
                        raise BatchError("destination directory mapping changed before publication")
                    entry["state"] = "publishing"
                    _save_journal(vault, journal)
                    if authority == "wiki-ledger":
                        _validate_ledger_operations(vault, [journal["bundle"]["operations"][entry["index"]]],
                                                    publication=True,
                                                    original_preimages={entry["path"]: base64.b64decode(entry["beforeContent"]) if entry["beforeContent"] is not None else None},
                                                    current_batch_id=journal["batchId"])
                    latest = _read_at(parent, name)
                    if (sha(latest) if latest is not None else None) != entry["beforeHash"]:
                        raise BatchError(f"target changed immediately before publication: {entry['path']}")
                    if _index_only_upgrade(journal):
                        _require_approved_config(journal, config)
                    if entry["beforeHash"] is None:
                        try:
                            os.link(temp_name, name, src_dir_fd=stage, dst_dir_fd=parent,
                                    follow_symlinks=False)
                        except FileExistsError as exc:
                            raise BatchError(f"create-only target appeared immediately before publication; preserving concurrent bytes: {entry['path']}") from exc
                        os.unlink(temp_name, dir_fd=stage)
                    else:
                        os.replace(temp_name, name, src_dir_fd=stage, dst_dir_fd=parent)
                    os.fsync(stage)
                    os.fsync(parent)
                    if owned_index:
                        OWNERSHIP.record_sync(vault, entry["path"], index_before,
                                              journal["bundle"]["operations"][entry["index"]]["content"].encode("utf-8"),
                                              baseline_clean=index_clean)
                finally:
                    if fd >= 0:
                        os.close(fd)
                    try:
                        os.unlink(temp_name, dir_fd=stage)
                    except FileNotFoundError:
                        pass
            entry["state"] = "published"
            _save_journal(vault, journal)
        finally:
            os.close(parent)

def _publish(vault: Path, journal: dict, finalize: bool = True,
             selected_config: Path | None = None) -> None:
    config = _require_approved_config(journal, selected_config)
    _publish_entries(vault, journal, config)
    # The reserved root index is not a lifecycle page: there is no capture, log entry,
    # navigation sync, or retrieval obligation to finalize for this batch.
    if journal["authority"] in PAGE_AUTHORITIES and finalize and not _index_only_upgrade(journal):
        for entry in journal["entries"]:
            if not entry["recorded"]:
                _require_approved_config(journal, config)
                _record_lifecycle(vault, journal, entry)
        if journal["phase"] != "finalizing":
            journal["phase"] = "recorded"
            _save_journal(vault, journal)
            journal["phase"] = "finalizing"
            _save_journal(vault, journal)
        _require_approved_config(journal, config)
        _call_lifecycle(vault, vault, journal["batchId"], "finalize", config, journal["config"])
    if _index_only_upgrade(journal):
        _require_approved_config(journal, config)
    journal["phase"] = "complete"
    _save_journal(vault, journal)


def _index_only_upgrade(journal: dict) -> bool:
    return (journal["authority"] == "okf-upgrade" and len(journal["entries"]) == 1
            and journal["entries"][0]["path"] == ROOT_INDEX)


def _refuse_pending_lifecycle(vault: Path, state_path: Path) -> None:
    state = LIFECYCLE.load_state(state_path, vault)
    if any(entry["captures"] for entry in state["pending"].values()):
        raise BatchError("another writer session owns pending wiki work; recover or finalize it first")


def apply(vault: Path, bundle: dict, config: Path, plan_hash: str, authority: str = "wiki-page",
          *, cli_binding: dict | None = None, cli_plan_hash: str | None = None, on_persisted=None) -> dict:
    vault = Path(vault).resolve(strict=True)
    bundle = validate_bundle(bundle)
    # Bind identity/content before locking; inspect target preconditions after
    # checking completed journals so an exact replay can be a verified no-op.
    approval_plan = _approval_plan(vault, bundle, config, authority)
    if sha(canonical_json(approval_plan)) != plan_hash:
        raise BatchError("approval hash does not match current vault/config/content plan")
    with _locked(vault):
        directory = _journal_dir(vault, False)
        target_ids = {PurePosixPath(op["path"]).stem for op in bundle["operations"]} if authority == "wiki-ledger" else set()
        unfinished = None
        for prior in directory.glob("*.json"):
            saved = _load_journal(vault, prior.stem)
            if saved["planHash"] == plan_hash and saved["phase"] == "complete":
                _verify_completed(vault, saved)
                return {"batchId": saved["batchId"], "planHash": plan_hash, "phase": "complete", "noop": True}
            if saved["phase"] not in {"complete", "rolled-back"}:
                if saved["planHash"] == plan_hash:
                    unfinished = "batch is unfinished; recover or roll it back first"
                elif target_ids and saved["authority"] == "wiki-ledger" and any(
                        PurePosixPath(e["path"]).stem in target_ids for e in saved["entries"]):
                    unfinished = "a matching wiki-ledger batch is unfinished; recover or roll it back first"
        if unfinished:
            raise BatchError(unfinished)
        planned = _plan(vault, bundle, config, authority)
        if planned["planHash"] != plan_hash:
            raise BatchError("approval hash does not match current plan")
        batch_id = str(uuid.uuid4())
        entries = []
        for index, (op, before) in enumerate(zip(bundle["operations"], planned["preimages"])):
            entries.append({"index": index, "path": op["path"], "beforeHash": op["expectedHash"],
                            "beforeContent": base64.b64encode(before).decode("ascii") if before is not None else None,
                            "afterHash": sha(op["content"].encode("utf-8")), "state": "pending",
                            "captured": False, "recorded": False})
        journal = {"version": 1, "batchId": batch_id, "vault": str(vault), "authority": authority,
                   "config": planned["plan"]["config"], "planHash": plan_hash, "bundle": bundle,
                   "entries": entries, "phase": "approved"}
        if cli_binding is not None:
            if not isinstance(cli_binding, dict) or cli_plan_hash != sha(canonical_json(cli_binding)):
                raise BatchError("CLI approval binding is invalid")
            journal["cliBinding"] = cli_binding
            journal["cliPlanHash"] = cli_plan_hash
        _require_approved_config(journal, config)
        if authority in PAGE_AUTHORITIES:
            _life, state_path, lock_path = LIFECYCLE.layout(vault, True)
            with LIFECYCLE.locked(lock_path):
                _refuse_pending_lifecycle(vault, state_path)
                _save_journal(vault, journal)
                if on_persisted is not None:
                    on_persisted()  # Lift the bridge deadline as soon as the journal is durable.
                for entry in journal["entries"]:
                    page = LIFECYCLE.resolve_page(vault, vault, str(vault / entry["path"]))
                    if page is not None:
                        LIFECYCLE.capture_locked(vault, page, f"batch-{batch_id}", "batch", state_path)
                        break
                # Index paths have no lifecycle capture to exclude a hook writer. Publish,
                # record ownership, and complete the journal before releasing this lock.
                if _index_only_upgrade(journal):
                    _publish(vault, journal, selected_config=config)
        else:
            _save_journal(vault, journal)
            if on_persisted is not None:
                on_persisted()
        if not _index_only_upgrade(journal):
            _publish(vault, journal, selected_config=config)
        return {"batchId": batch_id, "planHash": plan_hash, "phase": journal["phase"], "noop": False}


def recover(vault: Path, batch_id: str, config: Path | None = None, *, on_locked=None) -> dict:
    vault = Path(vault).resolve(strict=True)
    initial = _load_journal(vault, batch_id)
    require_valid_config(config or Path(initial["config"]["path"]))
    require_state_agreement(vault, config or Path(initial["config"]["path"]))
    _require_approved_config(initial, config)
    with _locked(vault):
        if on_locked is not None:
            on_locked()  # the writer lock is held: the MCP bridge lifts its deadline only after any lock wait
        journal = _load_journal(vault, batch_id)
        require_valid_config(config or Path(journal["config"]["path"]))
        approved_config = _require_approved_config(journal, config)
        if journal["version"] == 1:
            _validate_paths(journal["bundle"]["operations"], journal["authority"])
        _remove_batch_temps(vault, journal)
        if journal["phase"] == "complete":
            _verify_completed(vault, journal)
            return {"batchId": batch_id, "phase": "complete", "applied": True, "noop": True}
        if journal["phase"] in {"rollback-conflict", "rolled-back"}:
            raise BatchError("batch is in rollback recovery; use rollback, not apply/recover")
        _preflight_recovery(vault, journal)
        if journal["authority"] == "wiki-ledger":
            _validate_ledger_operations(vault, journal["bundle"]["operations"], publication=True,
                                        original_preimages=_journal_preimages(journal),
                                        current_batch_id=journal["batchId"])
        preimages = _journal_preimages(journal)
        for op in journal["bundle"]["operations"]:
            _validate_draft(vault, op, journal["authority"], preimages.get(op["path"]))
        if _index_only_upgrade(journal):
            _life, state_path, lock_path = LIFECYCLE.layout(vault, True)
            with LIFECYCLE.locked(lock_path):
                if journal["entries"][0]["state"] != "published":
                    _refuse_pending_lifecycle(vault, state_path)
                # Also recheck the published postimage and config under the lock for older journals.
                _publish(vault, journal, selected_config=approved_config)
        else:
            _publish(vault, journal, selected_config=approved_config)
        return {"batchId": batch_id, "phase": journal["phase"], "applied": True, "noop": False}


def rollback(vault: Path, batch_id: str, config: Path | None = None, *, on_locked=None) -> dict:
    # Rollback is preimage cleanup, not forward execution of the approved plan;
    # require a valid current config but do not require its old content identity.
    vault = Path(vault).resolve(strict=True)
    initial = _load_journal(vault, batch_id)
    require_valid_config(config or Path(initial["config"]["path"]))
    require_state_agreement(vault, config or Path(initial["config"]["path"]))
    with _locked(vault):
        if on_locked is not None:
            on_locked()  # as in recover: the MCP deadline covers only the lock wait
        journal = _load_journal(vault, batch_id)
        require_valid_config(config or Path(journal["config"]["path"]))
        if journal["version"] == 1:
            _validate_paths(journal["bundle"]["operations"], journal["authority"])
        if journal["phase"] == "rolled-back":
            return {"batchId": batch_id, "phase": "rolled-back", "rolledBack": True}
        if journal["phase"] in {"finalizing", "complete"}:
            raise BatchError("batch lifecycle finalization may have published; rollback is not allowed")
        _remove_batch_temps(vault, journal)
        conflicts = []
        for entry in reversed(journal["entries"]):
            if entry["state"] in {"pending", "rolled-back"}:
                continue
            path, parent, name = _target(vault, entry["path"], journal["authority"], allow_missing=True)
            if parent is None:
                conflicts.append(entry["path"])
                continue
            try:
                current = _read_at(parent, name)
                current_hash = sha(current) if current is not None else None
                if current_hash == entry["beforeHash"]:
                    os.fsync(parent)  # A previous rollback may have stopped after replace/unlink.
                    entry["state"] = "rolled-back"
                elif current_hash != entry["afterHash"]:
                    conflicts.append(entry["path"])
                    continue
                elif not LIFECYCLE.same_public_parent(path.parent, parent):
                    conflicts.append(entry["path"])
                    continue
                elif entry["beforeHash"] is None:
                    os.unlink(name, dir_fd=parent)
                    os.fsync(parent)
                    entry["state"] = "rolled-back"
                else:
                    previous = base64.b64decode(entry["beforeContent"])
                    if sha(previous) != entry["beforeHash"]:
                        raise BatchError("journal preimage is corrupt")
                    with _private_stage(parent, batch_id) as stage:
                        temp = "content"
                        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=stage)
                        try:
                            mode = stat.S_IMODE(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
                            with os.fdopen(fd, "wb") as stream:
                                fd = -1
                                stream.write(previous)
                                stream.flush()
                                os.fchmod(stream.fileno(), mode)
                                os.fsync(stream.fileno())
                            os.fsync(stage)
                            latest = _read_at(parent, name)
                            if (sha(latest) if latest is not None else None) != entry["afterHash"] or not LIFECYCLE.same_public_parent(path.parent, parent):
                                conflicts.append(entry["path"])
                                continue
                            os.replace(temp, name, src_dir_fd=stage, dst_dir_fd=parent)
                            os.fsync(stage)
                            os.fsync(parent)
                            entry["state"] = "rolled-back"
                        finally:
                            if fd >= 0:
                                os.close(fd)
                            try:
                                os.unlink(temp, dir_fd=stage)
                            except FileNotFoundError:
                                pass
            finally:
                os.close(parent)
            _save_journal(vault, journal)
        if conflicts:
            journal["phase"] = "rollback-conflict"
            _save_journal(vault, journal)
            return {"batchId": batch_id, "phase": journal["phase"], "rolledBack": False, "conflicts": conflicts}
        if journal["authority"] in PAGE_AUTHORITIES:
            # A crash can occur after the first capture but before its journal
            # acknowledgement. Recover that ownership before clearing it.
            _, state_path, lock_path = LIFECYCLE.layout(vault, True)
            with LIFECYCLE.locked(lock_path):
                state = LIFECYCLE.load_state(state_path, vault)
                for entry in journal["entries"]:
                    page = LIFECYCLE.resolve_page(vault, vault, str(vault / entry["path"]))
                    captures = state["pending"].get(str(page), {}).get("captures", {}) if page else {}
                    if "batch" in captures.get(f"batch-{batch_id}", {}):
                        entry["captured"] = True
            for entry in journal["entries"]:
                if entry["captured"] and not entry["recorded"]:
                    _record_lifecycle(vault, journal, entry)
            # A rollback leaves original bytes; lifecycle record/reconcile clears
            # no-op captures while preserving the lifecycle's existing owner rules.
            _call_lifecycle(vault, vault, batch_id, "finalize", config or Path(journal["config"]["path"]))
        journal["phase"] = "rolled-back"
        _save_journal(vault, journal)
        return {"batchId": batch_id, "phase": journal["phase"], "rolledBack": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "apply"):
        p = sub.add_parser(name)
        p.add_argument("bundle", type=Path)
        p.add_argument("--vault", required=True, type=Path)
        p.add_argument("--config", required=True, type=Path)
        p.add_argument("--authority", choices=tuple(sorted(AUTHORITIES)), default="wiki-page")
        if name == "apply":
            p.add_argument("--plan-hash", required=True)
    for name in ("recover", "rollback"):
        p = sub.add_parser(name)
        p.add_argument("batch_id")
        p.add_argument("--vault", required=True, type=Path)
    args = parser.parse_args()
    try:
        # A selected profile is checked before anything is read or written; recover and rollback then use its file,
        # as the CLI does, instead of the one the journal recorded.
        selected = None
        if CONFIG.profile_name() is not None:
            selected = CONFIG.default_config_path(getattr(args, "config", None))
        if args.command in {"inspect", "apply"}:
            bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
            result = inspect(args.vault, bundle, args.config, args.authority) if args.command == "inspect" else apply(args.vault, bundle, args.config, args.plan_hash, args.authority)
        elif args.command == "recover":
            result = recover(args.vault, args.batch_id, selected)
        else:
            result = rollback(args.vault, args.batch_id, selected)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (BatchError, CONFIG.ProfileError, LIFECYCLE.LifecycleError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"wiki-batch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
