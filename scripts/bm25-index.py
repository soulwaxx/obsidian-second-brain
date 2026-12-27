#!/usr/bin/env python3
"""Explicitly build current/historical BM25 views with original source hashes."""
import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import time
import unicodedata
from pathlib import Path

from config_contract import SEMANTIC_DEFAULTS, load_state_layout
import bm25_history
import bm25_postings
import bm25_sources
import retrieval_policy
import retrieval_projection as projection
from retrieval_tokenizer import tokens, whole_tokens, split_tokens

HEADING = re.compile(r"(?m)^#\s+(.+?)\s*#*\s*$")
DEFAULT_INDEX = Path(".vault-meta/retrieval/bm25.json")
RESERVED = {"index.md", "log.md", "_plan.md"}
MAX_COUNT = 2**31 - 1
INDEX_VERSION = 2
# Bump whenever tokenizer or title extraction semantics change.
LEXICAL_SCHEME = "nfkc-casefold-whole-alias-v1"


def eligible(path, root, *, discovery=False):
    root = Path(root).resolve()
    wiki = root / "wiki"
    if wiki.is_symlink():
        return False
    try:
        rel = path.relative_to(wiki)
        resolved = path.resolve(strict=True)
        resolved.relative_to(wiki.resolve(strict=True))
    except ValueError:
        return False
    except OSError:
        if discovery:
            raise
        return False
    return (not path.is_symlink()
            and path.is_file()
            and all(bm25_sources.visible(part, RESERVED) for part in rel.parts))


def state_layout_for(root):
    """The vault's resolved state layout (okf_mw/state_layout.py); None when that module is unavailable.

    Unavailable means the unchanged ``.vault-meta`` layout. A mismatched or invalid marker raises
    ``state_layout.StateLayoutError`` (an OSError), which every caller reports as a refusal; an unsafe state root reads
    as no marker (obsidian-git never depends on it, and ``selected_state_agreement`` refuses it for external/none).
    """
    module = load_state_layout()
    return None if module is None else module.resolve(root, tolerate_unsafe_root=True)


def state_file(root, rel):
    """Where this vault keeps a ``.vault-meta/...`` default such as DEFAULT_INDEX (external layout: the state directory)."""
    module = load_state_layout()
    return Path(root) / rel if module is None else module.state_path(root, rel)


def state_chain(root, *subdirs):
    """Directories to symlink-check before trusting a state path: ``.vault-meta`` and ``<subdirs>``, or the external chain."""
    layout = state_layout_for(root)
    if layout is None:
        meta = Path(root) / ".vault-meta"
        return (meta, *(meta.joinpath(*subdirs[:i + 1]) for i in range(len(subdirs))))
    return layout.chain(*subdirs)


def external_layout(root):
    """The resolved external state layout of the vault, or None for the ``.vault-meta`` layout."""
    layout = state_layout_for(root)
    return layout if layout is not None and layout.external else None


def safe_output(root, output):
    root = Path(root).resolve()
    layout = external_layout(root)
    output = Path(output)
    if layout is not None:
        return _safe_external_output(layout, output)
    if not output.is_absolute():
        output = root / output
    try:
        rel = output.relative_to(root)
    except ValueError as exc:
        raise ValueError("index output must be inside the vault") from exc
    if ".." in rel.parts:
        raise ValueError("index output must not traverse outside the vault")
    if rel.parts[:2] != (".vault-meta", "retrieval") or len(rel.parts) < 3:
        raise ValueError("index output must be inside .vault-meta/retrieval/")
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing symlinked index path: {current}")
    return output


def _safe_external_output(layout, output):
    """An index output of an external layout: only the resolved retrieval directory (a ``.vault-meta/...`` default maps there)."""
    module = load_state_layout()
    output = module.state_path(layout.vault, output) if not output.is_absolute() else output
    if ".." in output.parts:
        raise ValueError("index output must not traverse outside the retrieval state directory")
    try:
        rel = output.relative_to(layout.retrieval)
    except ValueError as exc:
        raise ValueError(f"index output must be inside {layout.retrieval}/") from exc
    if not rel.parts:
        raise ValueError(f"index output must be inside {layout.retrieval}/")
    current = layout.retrieval
    for path in (*layout.chain("retrieval"), *(current.joinpath(*rel.parts[:i + 1]) for i in range(len(rel.parts)))):
        if path.is_symlink():
            raise ValueError(f"refusing symlinked index path: {path}")
    return output


def open_output_parent(root, output, *, create=True):
    """Open cache parents without following symlinks, optionally creating them."""
    external = external_layout(root)
    if external is not None:
        root = Path(external.root)
    rel = output.relative_to(root)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(root, flags)
    current = root
    try:
        for part in rel.parts[:-1]:
            current = current / part
            if create:
                try:
                    if external is not None:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    else:
                        os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        actual = os.stat(current, follow_symlinks=False)
        opened = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"index parent changed during build: {current}")
        return fd, current
    except BaseException:
        os.close(fd)
        raise


def markdown_sources(root):
    """Return eligible source paths, preserving the original caller contract."""
    root = Path(root).resolve()
    return [root / page for page in bm25_sources.scan(root, RESERVED)]


def source_manifest(root):
    """Deep hashes of all eligible original sources, including empty pages."""
    root = Path(root).resolve()
    scanned = bm25_sources.scan(root, RESERVED)
    hashes = {}
    for page, expected in scanned.items():
        raw, actual = bm25_sources.read_source(root, page, RESERVED)
        if actual != expected:
            raise ValueError("index source changed while reading")
        hashes[page] = hashlib.sha256(raw).hexdigest()
    if bm25_sources.scan(root, RESERVED) != scanned:
        raise ValueError("index sources changed while reading")
    return hashes


def source_freshness(root, data, deep=False):
    root = Path(root).resolve()
    scanned = bm25_sources.scan(root, RESERVED)
    hashes, stats = data["sourceHashes"], data["sourceStats"]
    if scanned.keys() != hashes.keys() or scanned.keys() != stats.keys():
        return "stale"
    for page, expected in scanned.items():
        if deep or expected != stats[page]:
            raw, actual = bm25_sources.read_source(root, page, RESERVED)
            if actual != expected or hashlib.sha256(raw).hexdigest() != hashes[page]:
                return "stale"
    if bm25_sources.scan(root, RESERVED) != scanned:
        return "stale"
    return "current-by-hash" if deep else "current-by-stat"


def output_identity(output):
    try:
        info = output.lstat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    except FileNotFoundError:
        return None


def lexical_identity():
    return {"scheme": LEXICAL_SCHEME, "unicodeVersion": unicodedata.unidata_version}


def extract_page(raw):
    """Extract current and historical words, aliases and optional title identically."""
    text = raw.decode("utf-8", errors="replace")
    if not retrieval_policy.discoverable(text):
        return [([], [], None), ([], [], None)]  # excluded pages keep only their path, hash and stat
    views = []
    for body in (projection.current(text), text):
        words, aliases = split_tokens(body)
        heading = HEADING.search(body) if words else None
        title = whole_tokens(heading.group(1)) if heading else None
        views.append((words, aliases, title))
    return views


_IDENTITY_UNSET = object()


def build(root=Path("."), output=None, *, _initial_identity=_IDENTITY_UNSET):
    root = Path(root).resolve()
    output = safe_output(root, output if output is not None else DEFAULT_INDEX)
    initial_identity = (output_identity(output) if _initial_identity is _IDENTITY_UNSET
                        else _initial_identity)
    source_stats = bm25_sources.scan(root, RESERVED)
    source_hashes = {}
    documents = {}
    history = {}
    aliases = {}
    historical_aliases = {}
    titles = {}
    historical_titles = {}
    for rel, expected in source_stats.items():
        raw, actual = bm25_sources.read_source(root, rel, RESERVED)
        if actual != expected:
            raise ValueError("index source changed while reading")
        source_hashes[rel] = hashlib.sha256(raw).hexdigest()
        for (words, parts, title), docs, aliases_map, titles_map in zip(
                extract_page(raw), (documents, history), (aliases, historical_aliases),
                (titles, historical_titles)):
            if words:
                docs[rel] = words
                aliases_map[rel] = parts
                if title is not None:
                    titles_map[rel] = title
    if bm25_sources.scan(root, RESERVED) != source_stats:
        raise ValueError("index sources changed while reading")
    pages = sorted(source_hashes)
    lengths, postings = document_postings(documents)
    historical_lengths, historical_postings = document_postings(history)
    common = {"version": INDEX_VERSION, "titles": titles, "sourceHashes": source_hashes,
              "sourceStats": source_stats, "projectionScheme": projection.SCHEME,
              "policyScheme": retrieval_policy.SCHEME, "lexicalIdentity": lexical_identity()}
    data = {**common, "documents": len(lengths), "lengths": lengths,
            "terms": bm25_postings.pack(postings, pages),
            "aliasTerms": bm25_postings.pack(document_postings(aliases)[1], pages)}
    historical_data = {**common, "documents": len(historical_lengths), "lengths": historical_lengths,
                       "terms": bm25_postings.pack(historical_postings, pages),
                       "aliasTerms": bm25_postings.pack(document_postings(historical_aliases)[1], pages),
                       "rankingTitles": historical_titles}
    return publish_index(root, output, data, source_hashes, initial_identity, historical_data=historical_data)


def _content_digest(data):
    """Bind every reusable primary field; the sidecar is bound by its pointer."""
    content = {key: value for key, value in data.items() if key != "contentDigest"}
    return hashlib.sha256(bm25_history.encode(content)).hexdigest()


def _reusable_index(root, output, initial_identity):
    """Read only the pinned cache and its validated, fixed-name history sidecar."""
    fd, parent = open_output_parent(root, output, create=False)
    try:
        actual = os.stat(parent, follow_symlinks=False)
        opened = os.fstat(fd)
        if (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("index parent changed during update")
        primary_fd = os.open(output.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(primary_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("index must be a regular file")
            identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if identity != initial_identity:
                raise ValueError("index changed during update")
            data = json.load(stream)
        if not isinstance(data, dict) or data.get("contentDigest") != _content_digest(data):
            raise ValueError("missing or invalid reusable content digest")
        if data.get("lexicalIdentity") != lexical_identity():
            raise ValueError("unsupported lexical identity")
        if data.get("policyScheme") != retrieval_policy.SCHEME:
            raise ValueError("index may hold excluded pages")  # unchanged pages would be retained as they are
        pointer = bm25_history.validate_pointer(data.get("history"))
        historical = bm25_history.load_sidecar(fd, output.name, pointer)
        for key in ("version", "projectionScheme", "policyScheme", "lexicalIdentity", "sourceHashes", "sourceStats", "titles"):
            if data.get(key) != historical.get(key):
                raise ValueError("inconsistent historical cache")
        return _validate_index(data), _validate_index(historical, historical=True)
    finally:
        os.close(fd)


def update(root=Path("."), output=None):
    """Incrementally rebuild both views from deep-hashed sources, or build on cache failure."""
    root = Path(root).resolve()
    output = safe_output(root, output if output is not None else DEFAULT_INDEX)
    initial_identity = output_identity(output)
    if initial_identity is None:
        return build(root, output, _initial_identity=initial_identity)
    try:
        current, historical = _reusable_index(root, output, initial_identity)
        # Materialize all postings before trusting them, including their lazy record validation.
        views = []
        for data in (current, historical):
            views.append({key: {word: dict(entries) for word, entries in data[key].items()}
                          for key in ("terms", "aliasTerms")})
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return build(root, output, _initial_identity=initial_identity)

    source_stats = bm25_sources.scan(root, RESERVED)
    source_hashes = {}
    changed = {}
    for rel, expected in source_stats.items():
        raw, actual = bm25_sources.read_source(root, rel, RESERVED)
        if actual != expected:
            raise ValueError("index source changed while reading")
        digest = hashlib.sha256(raw).hexdigest()
        source_hashes[rel] = digest
        if current["sourceHashes"].get(rel) != digest:
            changed[rel] = raw
    if bm25_sources.scan(root, RESERVED) != source_stats:
        raise ValueError("index sources changed while reading")
    retained = set(source_hashes) - set(changed)
    for postings in views:
        for mapping in postings.values():
            for word in list(mapping):
                entries = mapping[word]
                for page in list(entries):
                    if page not in retained:
                        del entries[page]
                if not entries:
                    del mapping[word]

    lengths = [{page: length for page, length in data["lengths"].items() if page in retained}
               for data in (current, historical)]
    titles = {page: words for page, words in current["titles"].items() if page in retained}
    historical_titles = {page: words for page, words in historical["rankingTitles"].items() if page in retained}
    for page, raw in changed.items():
        for i, (words, aliases, title) in enumerate(extract_page(raw)):
            if not words:
                continue
            lengths[i][page] = len(words)
            for key, tokens_ in (("terms", words), ("aliasTerms", aliases)):
                for word in tokens_:
                    entries = views[i][key].setdefault(word, {})
                    entries[page] = entries.get(page, 0) + 1
            if title is not None:
                (titles if i == 0 else historical_titles)[page] = title
    pages = sorted(source_hashes)
    common = {"version": INDEX_VERSION, "titles": titles, "sourceHashes": source_hashes,
              "sourceStats": source_stats, "projectionScheme": projection.SCHEME,
              "policyScheme": retrieval_policy.SCHEME, "lexicalIdentity": lexical_identity()}
    result = []
    for i in range(2):
        result.append({**common, "documents": len(lengths[i]), "lengths": lengths[i],
                       "terms": bm25_postings.pack(views[i]["terms"], pages),
                       "aliasTerms": bm25_postings.pack(views[i]["aliasTerms"], pages)})
    result[1]["rankingTitles"] = historical_titles
    return publish_index(root, output, result[0], source_hashes, initial_identity, historical_data=result[1])


def document_postings(documents):
    postings = {}
    lengths = {}
    for page, words in documents.items():
        lengths[page] = len(words)
        frequencies = {}
        for word in words:
            frequencies[word] = frequencies.get(word, 0) + 1
        for word, count in frequencies.items():
            postings.setdefault(word, {})[page] = count
    return lengths, postings


def unique_temp_name(output_name):
    """Per-build temporary name; the embedded pid lets later builds spot dead owners."""
    return f"{output_name}.{os.getpid()}-{secrets.token_hex(8)}.tmp"


def _pid_alive(pid):
    # Liveness is judged on this host only. The cache is local (.vault-meta is never committed by
    # Obsidian Git, and an external state layout lives outside the vault), so a build on another
    # machine or container sharing the folder is not supported: its temp file could be removed,
    # and its final replace would then fail and be retried without corrupting the published index.
    if pid <= 0:
        return True  # never treat a nonsensical pid as dead
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        return True  # exists under another user, or cannot be judged: keep the file
    return True


LEGACY_TEMP_MIN_AGE = 600  # seconds; a live pre-fix build holds its temp file for seconds


def remove_stale_temps(parent_fd, output_name):
    """Delete temporary files left by killed builds of this output, best effort.

    Only direct children of the pinned directory are considered, and only when
    the name is exactly the unique-name pattern for this output (removed when
    its embedded pid is not a live process) or the fixed pre-fix name, which
    carries no pid (removed when older than LEGACY_TEMP_MIN_AGE). A candidate
    must be a regular file, never a symlink. Everything else is left alone; a
    leftover that is kept never blocks a build because names are unique.
    """
    pattern = re.compile(re.escape(output_name) + r"(?:\.([0-9]{1,10})-[0-9a-f]{16})?\.tmp")
    try:
        with os.scandir(parent_fd) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return
    for name in names:
        match = pattern.fullmatch(name)
        if not match:
            continue
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if match.group(1) is not None:
                if _pid_alive(int(match.group(1))):
                    continue
            elif time.time() - info.st_mtime < LEGACY_TEMP_MIN_AGE:
                continue
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            pass


def publish_index(root, output, data, source_hashes, initial_identity, *, historical_data):
    output_name = output.name
    if output.is_symlink():
        raise ValueError("refusing symlinked index output")
    private = external_layout(root) is not None
    parent_fd, parent_path = open_output_parent(root, output)
    owned = {}

    def recheck():
        actual = os.stat(parent_path, follow_symlinks=False)
        opened = os.fstat(parent_fd)
        if (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"index parent changed during build: {parent_path}")
        try:
            info = os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False)
            identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        except FileNotFoundError:
            identity = None
        if identity != initial_identity:
            raise ValueError("index output changed during build; refusing to replace concurrent update")

    def stage(name, payload):
        temp = unique_temp_name(name)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600 if private else 0o666, dir_fd=parent_fd)
        info = os.fstat(fd)
        owned[temp] = (info.st_dev, info.st_ino)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        return temp

    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        recheck()
        try:
            old_pointer = bm25_history.read_pointer(parent_fd, output_name)
        except (FileNotFoundError, ValueError):
            old_pointer = None
        slot = 1 - old_pointer["slot"] if old_pointer else 0
        side_name = bm25_history.sidecar_name(output_name, slot)
        try:
            info = os.stat(side_name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("refusing non-regular history destination")
        except FileNotFoundError:
            pass
        remove_stale_temps(parent_fd, output_name)
        remove_stale_temps(parent_fd, side_name)
        history_payload = bm25_history.encode(historical_data)
        pointer = bm25_history.pointer(slot, history_payload)
        data["history"] = pointer
        data["contentDigest"] = _content_digest(data)
        side_temp = stage(side_name, history_payload)
        primary_temp = stage(output_name, bm25_history.encode_primary(data, pointer))
        recheck()
        if source_manifest(root) != source_hashes:
            raise ValueError("index source changed during build; refusing stale publication")
        recheck()
        # Never replace a symlink introduced while the payloads were staged.
        try:
            info = os.stat(side_name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("refusing non-regular history destination")
        except FileNotFoundError:
            pass
        os.replace(side_temp, side_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        owned.pop(side_temp)
        os.fsync(parent_fd)
        recheck()
        os.replace(primary_temp, output_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        owned.pop(primary_temp)
        if historical_data["lengths"].keys() != source_hashes.keys():
            # Some page is not indexed, possibly because it is excluded now: the superseded
            # generation may still hold its text, so it does not outlive the switch.
            other = bm25_history.sidecar_name(output_name, 1 - slot)
            try:
                if stat.S_ISREG(os.stat(other, dir_fd=parent_fd, follow_symlinks=False).st_mode):
                    os.unlink(other, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        os.fsync(parent_fd)
    finally:
        for temp, identity in owned.items():
            try:
                info = os.stat(temp, dir_fd=parent_fd, follow_symlinks=False)
                if identity == (info.st_dev, info.st_ino):
                    os.unlink(temp, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        os.close(parent_fd)
    return data["documents"]


def _open_index_parent(path):
    path = Path(path)
    fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    return fd, path.name


def history_available(path, data):
    """Verify the routed sidecar's checksum without parsing its postings."""
    try:
        fd, name = _open_index_parent(path)
        try:
            pointer = bm25_history.read_pointer(fd, name)
            if data.get("history") != pointer:
                return False
            return bm25_history.sidecar_verified(fd, name, pointer)
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError):
        return False


def load_index(path, historical=False):
    parent_fd, name = _open_index_parent(path)
    try:
        if historical:
            try:
                data = bm25_history.load_sidecar(parent_fd, name, bm25_history.read_pointer(parent_fd, name))
            except FileNotFoundError:
                # A rebuild may have switched and removed the superseded sidecar in between.
                data = bm25_history.load_sidecar(parent_fd, name, bm25_history.read_pointer(parent_fd, name))
        else:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("index must be a regular file")
                data = json.load(stream)
    finally:
        os.close(parent_fd)
    return _validate_index(data, historical)


def _validate_index(data, historical=False):
    if not isinstance(data, dict) or data.get("version") != INDEX_VERSION:
        raise ValueError("unsupported or malformed index")
    if data.get("projectionScheme") != projection.SCHEME:
        raise ValueError("unsupported retrieval projection; rebuild with build")
    hashes, stats = data.get("sourceHashes"), data.get("sourceStats")
    if (not isinstance(hashes, dict) or not isinstance(stats, dict) or hashes.keys() != stats.keys()
            or any(not isinstance(page, str) or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for page, value in hashes.items())
            or any(not isinstance(value, list) or len(value) != 4
                   or any(type(n) is not int or n < 0 for n in value) for value in stats.values())):
        raise ValueError("malformed source manifest")
    lengths = data.get("lengths")
    if (not isinstance(lengths, dict) or type(data.get("documents")) is not int
            or data["documents"] != len(lengths) or data["documents"] > MAX_COUNT
            or not lengths.keys() <= hashes.keys()
            or any(type(n) is not int or not 0 < n <= MAX_COUNT for n in lengths.values())):
        raise ValueError("malformed document lengths")
    for key in ("titles", "rankingTitles") if historical else ("titles",):
        titles = data.get(key)
        allowed = hashes if historical and key == "titles" else lengths
        if (not isinstance(titles, dict) or any(page not in allowed or not isinstance(words, list)
                or any(not isinstance(word, str) for word in words) for page, words in titles.items())):
            raise ValueError("malformed titles")
    if not historical:
        bm25_history.validate_pointer(data.get("history"))
    pages = sorted(hashes)
    data["terms"] = bm25_postings.load(data.get("terms"), pages)
    data["aliasTerms"] = bm25_postings.load(data.get("aliasTerms"), pages)
    return data


def query_groups(data, text):
    """Rank exact whole-word matches first, then expansion-only backfill."""
    terms, query_aliases = split_tokens(text)
    if not terms:
        return [], []
    lengths = data["lengths"]
    postings = data["terms"]
    aliases = data["aliasTerms"]
    titles = data.get("rankingTitles", data.get("titles", {}))
    avg = sum(lengths.values()) / max(len(lengths), 1)
    k1, b = 1.5, 0.75

    def score(keys, expanded=False):
        scores = {}
        for term in keys:
            found = postings.get(term, {})
            if expanded and term in aliases:
                found = dict(found)
                for page, freq in aliases[term].items():
                    found[page] = found.get(page, 0) + freq
            if any(page not in lengths for page in found):
                raise ValueError("posting references a missing document")
            df = len(found)
            if not df:
                continue
            idf = math.log(1 + (len(lengths) - df + 0.5) / (df + 0.5))
            for page, freq in found.items():
                if expanded and page in primary:
                    continue
                norm = freq + k1 * (1 - b + b * lengths[page] / avg)
                scores[page] = scores.get(page, 0.0) + idf * freq * (k1 + 1) / norm
        return scores

    primary = score(terms)
    title_bonus = max(primary.values(), default=0.0)
    for page, title in titles.items():
        if title == terms and page in primary:
            primary[page] += title_bonus
    # Whole-only postings for primary query terms cannot add a backfill candidate.
    expanded_keys = dict.fromkeys(term for term in terms if term in aliases) | dict.fromkeys(query_aliases)
    expanded = score(expanded_keys, expanded=True)
    sort = lambda scores: sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return sort(primary), sort(expanded)


def query(data, text):
    primary, expanded = query_groups(data, text)
    return primary + expanded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "update"), help="fully rebuild the local index, or update it incrementally")
    parser.add_argument("--vault", type=Path, default=Path("."), help="vault root (default: current directory)")
    parser.add_argument("--index", type=Path, help="index file under .vault-meta/retrieval/, or under the external retrieval state directory when the vault uses one (default: bm25.json there)")
    parser.add_argument("--semantic-chunks", action="store_true", help="also explicitly build optional local semantic chunk cache")
    parser.add_argument("--config", type=Path, help="config JSON whose features.semantic supplies the semantic build defaults (default: OBSIDIAN_AGENT_CONFIG or the standard user config)")
    parser.add_argument("--ollama-url", help="loopback Ollama URL for explicit semantic chunk builds (default: features.semantic.ollamaUrl, http://127.0.0.1:11434)")
    parser.add_argument("--ollama-model", help=f"already-installed embedding model; no download is attempted (default: features.semantic.model, {SEMANTIC_DEFAULTS['model']})")
    parser.add_argument("--prompt-profile", help="embedding prompt profile: auto, none, a built-in name (default: features.semantic.promptProfile, auto)")
    parser.add_argument("--timeout", type=float, help="model-identity timeout in seconds (default: features.semantic.queryTimeout, 8)")
    parser.add_argument("--batch-size", type=int, help="maximum inputs per embedding request (default: features.semantic.batchSize, 16)")
    parser.add_argument("--batch-timeout", type=float, help="timeout in seconds for each embedding batch request (default: features.semantic.batchTimeout, 60)")
    parser.add_argument("--chunk-max-chars", type=int, default=1800, help="maximum source characters per semantic chunk")
    parser.add_argument("--chunk-target-chars", type=int, default=1000, help="target source characters per semantic chunk")
    args = parser.parse_args()
    try:
        root = args.vault.resolve()
        # build/update write the derived cache: refuse before touching anything when the selected config's sync.owner
        # and the vault's state layout disagree (--config, else the hook's config selection).
        from config_contract import selected_state_agreement
        if disagreement := selected_state_agreement(root, args.config):
            raise ValueError(disagreement)
        from wiki_lifecycle import retrieval_status, acknowledge_retrieval
        token = retrieval_status(root).get("token")
        count = (update if args.command == "update" else build)(root, args.index)
        if token and safe_output(root, args.index or DEFAULT_INDEX) == safe_output(root, DEFAULT_INDEX):
            acknowledge_retrieval(root, token)
    except (OSError, UnicodeError, ValueError) as exc:
        parser.exit(1, f"bm25-index: {exc}\n")
    print(f"Indexed {count} Markdown pages")
    if args.semantic_chunks:
        try:
            from config_contract import load_config, semantic_settings
            from module_loading import load_source
            import semantic_profiles
            module = load_source("semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))
            config_file = (args.config or Path(os.environ.get("OBSIDIAN_AGENT_CONFIG") or Path.home() / ".config/obsidian-second-brain/properties.json")).expanduser().absolute()
            config, config_error = load_config(config_file)
            profile = args.prompt_profile
            if profile is not None and profile not in semantic_profiles.PROFILE_NAMES:
                raise ValueError(f"--prompt-profile must be one of {', '.join(semantic_profiles.PROFILE_NAMES)}")
            options = semantic_profiles.resolve(semantic_settings(None if config_error else config), url=args.ollama_url, model=args.ollama_model,
                                                timeout=args.timeout, profile=profile, batch_size=args.batch_size, batch_timeout=args.batch_timeout)
            result = module.build(args.vault, options["url"], options["model"], timeout=options["timeout"],
                                  max_chars=args.chunk_max_chars, target_chars=args.chunk_target_chars,
                                  batch_size=options["batchSize"], batch_timeout=options["batchTimeout"], prompt=options["prompt"])
            print(f"Semantic chunks: indexed {result['indexed']}, reused {result['reused']}, deferred {len(result['deferred'])}; "
                  f"embedded {result['embeddedInputs']} inputs/{result['embeddedChars']} chars, reused {result['reusedInputs']} inputs; "
                  f"{result['buildSeconds']:.3f}s, {result['cacheBytes']} cache bytes")
            if result["migration"]:
                print("Model migration: " + ("complete; the new cache now serves" if result["migration"] == "complete"
                                              else "in progress; the previous cache keeps serving until every page is indexed"))
            for rel, reason in list(result["deferredReasons"].items())[:20]:
                print(f"Deferred {rel}: {reason}")
            if len(result["deferredReasons"]) > 20:
                print(f"... and {len(result['deferredReasons']) - 20} more deferred pages")
        except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
            print(f"Semantic chunks unavailable ({exc}); page-level BM25 remains available", file=__import__("sys").stderr)



if __name__ == "__main__":
    main()
