#!/usr/bin/env python3
"""Explicit local semantic chunk/cache builder.

API for retrieval consumers: ``build(vault, endpoint, model, ...)`` writes
``.vault-meta/retrieval/chunks.json``. Cache schema v1 has a ``pages`` map keyed
by vault-relative Markdown path. Entries contain page ``contentHash``, model
name/digest, algorithm/settings, exact input hashes/scheme, and ordered chunks.
The optional ``inputVectors`` namespace stores verified exact projected raw-unit
vectors separately from their pooled chunks; legacy pooled caches require an
explicit population build. Only reachable inputs survive manual maintenance.
Each chunk contains context-prefixed ``text``, original-page ``start``/``end`` character offsets,
``sourceHash``, and an embedding vector. A missing entry means no current
semantic evidence; callers must fall back to page BM25. Builds are explicit and
never install/download models. ``text_units``, ``semantic_chunks`` and
``heading_chunks`` are also stable focused-test/benchmark interfaces.

Builds send each page's missing units to ``/api/embed`` in bounded batches (at most
``batch_size`` inputs and ``batch_chars`` characters each) with a per-batch
``batch_timeout`` that is separate from the query ``timeout``. A page is indexed only
when all its batches succeed; otherwise the whole page is deferred and the build result
names a reason per page in ``deferredReasons`` (``deferred`` stays the list of paths).
The cache's top-level ``coverage`` map (page path -> ``contentHash``) is written ahead
of the large ``inputVectors``/``pages`` maps (``sort_keys``), so ``read_coverage`` can
report coverage without parsing vectors; the small ``identity`` map (model, digest, scheme and
prompt profile) follows it for the same reason (``read_identity``).

Prompt profiles (``semantic_profiles.py``): a model-specific query and document prefix. The document
prefix is added to each embedded unit (never stored in the chunk text). Both prefixes are part of the
cache namespace through ``input_scheme``: raw text keeps ``INPUT_SCHEME`` (existing caches stay valid),
any prefix appends a digest of it, so a profile change re-embeds instead of mixing vector spaces.

Model migration: when the served cache (``chunks.json``) was built for another model or scheme, ``build``
works in ``chunks.next.json`` (resumable across runs) and replaces ``chunks.json`` in one atomic publish
only when every eligible page is indexed. Until then searches keep using the old cache with its own model
and prompt profile. At most one previous cache exists; the switch consumes it.
"""
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from module_loading import load_source
import retrieval_projection as projection
import semantic_profiles as profiles
from loopback_url import validate_loopback_url

_INDEX = load_source("bm25_index_for_chunks", str(Path(__file__).with_name("bm25-index.py")))
CACHE_VERSION = 1
INPUT_SCHEME = "current-strike-mask-raw-unit-pooled-v1"
_UNSET = object()
# v2: a chunk boundary never directly follows a heading unit (see _cut_allowed).
ALGORITHM = "semantic-adjacent-cosine-v2"
# Build batching. 16 inputs matches the measured Ollama batch in issue #97. The character cap
# bounds a batch of long units (units are <= max_chars, 1800 by default, so 16 can reach ~29k
# characters): 16,000 characters is ~14 s at the slowest measured throughput (qwen3-embedding:4b,
# ~1,100 chars/s), a 4x margin under the 60 s per-batch timeout; faster models use far less.
DEFAULT_BATCH_SIZE = 16
DEFAULT_BATCH_CHARS = 16000
DEFAULT_BATCH_TIMEOUT = 60.0
MAX_DETAIL_CHARS = 300
PROBE_INPUT = "obsidian-second-brain model probe"
DEFAULT_CACHE = Path(".vault-meta/retrieval/chunks.json")
NEXT_CACHE = Path(".vault-meta/retrieval/chunks.next.json")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s{0,3}(```+|~~~+)")
SENTENCE = re.compile(r"(?<=[.!?])\s+")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def local_endpoint(value):
    return validate_loopback_url(value).rstrip("/")


class ServiceError(OSError):
    """HTTP error from the loopback embedding service, with its own message (bounded, never page text)."""

    def __init__(self, status, detail):
        super().__init__(f"HTTP {status}" + (f": {detail}" if detail else ""))
        self.status = status
        self.detail = detail


def _bounded(value, limit=MAX_DETAIL_CHARS):
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _service_detail(error):
    """Ollama reports failures as {"error": "..."}; anything else is ignored."""
    try:
        body = json.loads(error.read(4096).decode("utf-8", errors="replace"))
        message = body.get("error") if isinstance(body, dict) else None
    except (OSError, ValueError):
        return ""
    return _bounded(message) if isinstance(message, str) else ""


def _request(endpoint, route, payload=None, timeout=8.0):
    url = validate_loopback_url(endpoint + route)
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        try:
            detail = _service_detail(error)
        finally:
            error.close()
        raise ServiceError(error.code, detail) from None
    with response:
        return json.loads(response.read().decode("utf-8"))


def _canonical_model_name(name):
    """Treat an untagged model's final path component as Ollama's :latest tag."""
    if not isinstance(name, str) or not name:
        return None
    terminal = name.rsplit("/", 1)[-1]
    return name if ":" in terminal else name + ":latest"


def model_digest(endpoint, model, timeout=8.0, why=None):
    """Return the digest for an installed model, matching Ollama's :latest aliases, else None.

    A ``why`` dict receives ``reason`` when there is no digest: ``timeout``, ``endpoint-unavailable`` (no answer
    or an unusable one) or ``model-unverified`` (the service answered but the model is not installed)."""
    why = {} if why is None else why
    requested = _canonical_model_name(model)
    if requested is None:
        why["reason"] = "model-unverified"
        return None
    try:
        data = _request(endpoint, "/api/tags", timeout=timeout)
        models = data.get("models", [])
        for entry in models:
            if not isinstance(entry, dict):
                continue
            names = (entry.get("name"), entry.get("model"))
            if any(_canonical_model_name(name) == requested for name in names):
                value = entry.get("digest")
                if isinstance(value, str) and value:
                    return value
                break
    except (OSError, ValueError, KeyError, TypeError) as exc:
        why["reason"] = "timeout" if failure(exc)[0] == "timeout" else "endpoint-unavailable"
        return None
    why["reason"] = "model-unverified"
    return None


def embeddings(inputs, endpoint, model, timeout=8.0):
    if not inputs:
        return []
    data = _request(endpoint, "/api/embed", {"model": model, "input": inputs}, timeout)
    vectors = data["embeddings"]
    if not isinstance(vectors, list) or len(vectors) != len(inputs):
        raise ValueError("embedding service returned an invalid embedding count")
    result = []
    dimension = None
    for vector in vectors:
        if not isinstance(vector, list) or not vector:
            raise ValueError("embedding service returned an invalid vector")
        if dimension is None:
            dimension = len(vector)
        if len(vector) != dimension or any(not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x) for x in vector):
            raise ValueError("embedding service returned malformed vector values")
        result.append([float(x) for x in vector])
    return result


def failure(exc):
    """Classify an embedding failure as (code, detail); detail never contains page text."""
    if isinstance(exc, ServiceError):
        return f"http-{exc.status}", exc.detail
    if isinstance(exc, TimeoutError) or (isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)):
        return "timeout", ""
    if isinstance(exc, OSError):
        return "unavailable", _bounded(exc.reason if isinstance(exc, urllib.error.URLError) else exc)
    # json.JSONDecodeError, a missing "embeddings" key, or a malformed vector from our own checks.
    return "invalid-response", _bounded(exc if isinstance(exc, ValueError) else type(exc).__name__)


class Deferral(Exception):
    """A page that cannot be indexed now; ``reason`` is ``code`` or ``code: detail``."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Stopped(Deferral):
    """The caller's ``should_stop`` ended the build; pages not yet indexed are deferred with this reason."""


def _batches(values, size, max_chars):
    batch, chars = [], 0
    for value in values:
        if batch and (len(batch) >= size or chars + len(value) > max_chars):
            yield batch
            batch, chars = [], 0
        batch.append(value)
        chars += len(value)
    if batch:
        yield batch


def embed_in_batches(values, endpoint, model, batch_size, batch_chars, batch_timeout, dimension=None,
                     on_batch=None, should_stop=None):
    """Embed ``values`` in bounded requests, each with its own timeout; all-or-nothing.

    Raises ``Deferral`` naming the first failing batch, or ``Stopped`` when ``should_stop()`` is true before a
    request. ``on_batch(count, chars)`` runs after each successful request. Returns (vectors, dimension)."""
    groups = list(_batches(values, batch_size, batch_chars))
    vectors = []
    for number, group in enumerate(groups, 1):
        where = f"batch {number}/{len(groups)}"
        if should_stop and should_stop():
            raise Stopped(f"stopped: the caller ended the build ({where})")
        try:
            got = embeddings(group, endpoint, model, batch_timeout)
            if len(got) != len(group):
                raise ValueError("invalid embedding count")
            if dimension is None and got:
                dimension = len(got[0])
            if any(not valid_vector(vector, dimension) for vector in got):
                raise ValueError("incompatible embedding dimensions or values")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            code, detail = failure(exc)
            if code == "timeout":
                detail = f"no response within {batch_timeout:g}s"
            raise Deferral(f"{code}: {detail} ({where})" if detail else f"{code} ({where})") from None
        vectors.extend(got)
        if on_batch:
            on_batch(len(group), sum(map(len, group)))
    return vectors, dimension


def probe_model(endpoint, model, timeout=8.0):
    """Embed one short fixed string; report whether the model loads and Ollama's own error if not."""
    result = {"model": model, "loads": False, "code": None, "error": None, "dimension": None}
    started = time.perf_counter()
    try:
        url = local_endpoint(endpoint)
    except ValueError as exc:
        return {**result, "code": "invalid-endpoint", "error": _bounded(exc), "seconds": 0.0}
    try:
        result.update({"loads": True, "dimension": len(embeddings([PROBE_INPUT], url, model, timeout)[0])})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        code, detail = failure(exc)
        result.update({"loads": False, "code": code,
                       "error": f"no response within {timeout:g}s" if code == "timeout" else detail or None})
    result["seconds"] = round(time.perf_counter() - started, 3)
    return result


def _split_oversized(text, start, max_chars):
    """Split long paragraphs on sentence/line boundaries, retaining exact offsets."""
    units = []
    cursor = 0
    while cursor < len(text):
        end = min(cursor + max_chars, len(text))
        if end < len(text):
            candidates = [match.end() for match in SENTENCE.finditer(text, cursor, end)]
            if candidates:
                end = candidates[-1]
            else:
                newline = text.rfind("\n", cursor, end)
                if newline > cursor:
                    end = newline + 1
        if end <= cursor:
            end = min(cursor + max_chars, len(text))
        units.append({"start": start + cursor, "end": start + end, "text": text[cursor:end]})
        cursor = end
    return units


def text_units(text, max_chars=1200):
    """Produce ordered paragraph/heading/code-block atoms with original character offsets."""
    if max_chars < 64:
        raise ValueError("max_chars must be at least 64")
    lines = text.splitlines(keepends=True)
    offsets = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    units = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        begin = index
        fence = FENCE.match(line)
        heading = HEADING.match(line.rstrip("\r\n"))
        if fence:
            marker = fence.group(1)
            index += 1
            while index < len(lines):
                current = lines[index]
                index += 1
                closing = FENCE.match(current)
                if closing and closing.group(1)[0] == marker[0] and len(closing.group(1)) >= len(marker):
                    break
        elif heading:
            index += 1
        else:
            index += 1
            while index < len(lines) and lines[index].strip() and not HEADING.match(lines[index].rstrip("\r\n")) and not FENCE.match(lines[index]):
                index += 1
        start = offsets[begin]
        end = offsets[index] if index < len(offsets) else len(text)
        value = text[start:end]
        if len(value) > max_chars:
            units.extend(_split_oversized(value, start, max_chars))
        else:
            units.append({"start": start, "end": end, "text": value})
    return units


def _cosine(left, right):
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def _markdown_headings(source):
    """Yield real Markdown headings, ignoring heading-like lines inside code fences."""
    position = 0
    fence = None
    for line in source.splitlines(keepends=True):
        marker = FENCE.match(line)
        if marker:
            value = marker.group(1)
            if fence is None:
                fence = value
            elif value[0] == fence[0] and len(value) >= len(fence):
                fence = None
            position += len(line)
            continue
        if fence is None:
            heading = HEADING.match(line.rstrip("\r\n"))
            if heading:
                yield position, heading.group(1), heading.group(2)
        position += len(line)


def _context(source, relpath, start, end):
    title = Path(relpath).stem.replace("-", " ")
    headings = list(_markdown_headings(source))
    for _, depth, value in headings:
        if len(depth) == 1:
            title = value
            break
    active = []
    for position, hashes, value in headings:
        if position >= start:
            break
        level = len(hashes)
        active = [(depth, heading) for depth, heading in active if depth < level]
        if level > 1:
            active.append((level, value))
    return title, [value for _, value in active]


def _fence_state(source, offset):
    state = None
    for line in source[:offset].splitlines():
        match = FENCE.match(line)
        if not match:
            continue
        marker = match.group(1)
        if state is None:
            state = marker
        elif marker[0] == state[0] and len(marker) >= len(state):
            state = None
    return state


def _render(relpath, source, start, end):
    title, headings = _context(source, relpath, start, end)
    prefix = f"Title: {title}\n"
    if headings:
        prefix += "Heading: " + " > ".join(headings) + "\n"
    opening = _fence_state(source, start)
    closing = _fence_state(source, end)
    body = source[start:end]
    if opening:
        body = opening + "\n" + body
    if closing:
        body += "\n" + closing[:3]
    return prefix + body


def _is_heading(unit):
    line = unit["text"].rstrip("\r\n")
    return "\n" not in line and bool(HEADING.match(line))


def _cut_allowed(units, idx):
    """A cut before units[idx] must not strand a heading away from its body."""
    return idx >= len(units) or not _is_heading(units[idx - 1])


def _chunks(relpath, source, vectors, max_chars, target_chars, strategy):
    units = text_units(source, max_chars)
    if len(units) != len(vectors):
        raise ValueError("one embedding is required per text unit")
    groups = []
    first = 0
    while first < len(units):
        last = first + 1
        while last < len(units):
            length = units[last]["end"] - units[first]["start"]
            if length > max_chars:
                break
            if length >= target_chars:
                break
            last += 1
        if last < len(units) and units[last]["end"] - units[first]["start"] <= max_chars:
            # Choose the most semantically distinct adjacent pair near the target.
            lower = max(first + 1, last - max(3, (target_chars // max(1, max_chars // 4))))
            # Fallbacks keep a heading with its body: include units[last] (it fits
            # by the branch condition), then try earlier cuts.
            candidates = ([idx for idx in range(lower, last + 1) if _cut_allowed(units, idx)]
                          or [idx for idx in [last + 1] if _cut_allowed(units, idx)]
                          or [idx for idx in range(first + 1, lower) if _cut_allowed(units, idx)]
                          or range(lower, last + 1))
            boundary = min(candidates, key=lambda idx: (
                _cosine(vectors[idx - 1], vectors[idx]) if idx < len(units) else 1.0,
                abs(units[idx - 1]["end"] - units[first]["start"] - target_chars), idx))
            last = boundary
        else:
            # Size-forced cut: move a trailing heading to the next chunk. A heading
            # alone remains only when its following unit cannot fit beside it.
            while last - 1 > first and not _cut_allowed(units, last):
                last -= 1
        group = units[first:last]
        start, end = group[0]["start"], group[-1]["end"]
        body = source[start:end]
        rendered = _render(relpath, source, start, end)
        # Context metadata is intentionally outside source offsets, but also bounded.
        if len(rendered) > max_chars + 512:
            raise ValueError("chunk context exceeds bounded metadata allowance")
        groups.append({"text": rendered, "start": start, "end": end,
                       "sourceHash": sha256(body), "vector": _mean(vectors[first:last]),
                       "strategy": strategy})
        first = last
    return groups


def _mean(vectors):
    if not vectors:
        return []
    return [sum(vector[i] for vector in vectors) / len(vectors) for i in range(len(vectors[0]))]


def semantic_chunks(relpath, source, vectors, max_chars=1800, target_chars=1000):
    if target_chars < 1 or target_chars > max_chars:
        raise ValueError("target_chars must be between 1 and max_chars")
    dimension = None
    for vector in vectors:
        if not isinstance(vector, list) or not vector:
            raise ValueError("semantic chunk vectors must be nonempty lists")
        if dimension is None:
            dimension = len(vector)
        if len(vector) != dimension or any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) for value in vector):
            raise ValueError("semantic chunk vectors must have one finite shared dimension")
    return _chunks(relpath, source, vectors, max_chars, target_chars, ALGORITHM)


def heading_chunks(relpath, source, max_chars=1800):
    """Deterministic heading-aware baseline for benchmark comparison only."""
    units = text_units(source, max_chars)
    groups, first = [], 0
    for index, unit in enumerate(units):
        if index > first and HEADING.match(unit["text"].strip().splitlines()[0]):
            start, end = units[first]["start"], units[index - 1]["end"]
            groups.append((first, index, start, end))
            first = index
    if first < len(units):
        groups.append((first, len(units), units[first]["start"], units[-1]["end"]))
    chunks = []
    for _, _, start, end in groups:
        if end - start > max_chars:
            # Retain bounded chunks even where a heading section is long.
            subunits = [item for item in units if start <= item["start"] < end]
            chunk_start, chunk_end = subunits[0]["start"], subunits[0]["end"]
            for item in subunits[1:]:
                if item["end"] - chunk_start > max_chars:
                    body = source[chunk_start:chunk_end]
                    chunks.append({"text": _render(relpath, source, chunk_start, chunk_end), "start": chunk_start,
                                   "end": chunk_end, "sourceHash": sha256(body), "strategy": "heading-baseline-v1"})
                    chunk_start = item["start"]
                chunk_end = item["end"]
            end = chunk_end
            for chunk_start, chunk_end in [(chunk_start, end)]:
                body = source[chunk_start:chunk_end]
                chunks.append({"text": _render(relpath, source, chunk_start, chunk_end), "start": chunk_start,
                               "end": chunk_end, "sourceHash": sha256(body), "strategy": "heading-baseline-v1"})
        else:
            body = source[start:end]
            chunks.append({"text": _render(relpath, source, start, end), "start": start, "end": end,
                           "sourceHash": sha256(body), "strategy": "heading-baseline-v1"})
    return chunks


def _settings(max_chars, target_chars):
    return {"algorithm": ALGORITHM, "maxChars": max_chars, "targetChars": target_chars}


def input_scheme(prompt=None):
    """Cache-namespace scheme of the embedded inputs: ``INPUT_SCHEME`` for raw text, else with a prompt digest."""
    return INPUT_SCHEME + profiles.scheme_suffix(prompt)


def _prompt_options(prompt):
    """The ``inputVectors.options`` of a prompt profile: ``{}`` for raw text (the pre-profile value)."""
    prompt = profiles.prompt_of(prompt)
    return {"promptProfile": prompt} if profiles.scheme_suffix(prompt) else {}


def cache_identity(cache):
    """``{model, scheme, modelDigest, prompt}`` the cache was built for, or None for an empty or unreadable one.

    Caches written before the ``identity`` map are read from ``inputVectors`` or the first page (raw text)."""
    if not isinstance(cache, dict):
        return None
    found = cache.get("identity")
    if not (isinstance(found, dict) and isinstance(found.get("model"), str) and isinstance(found.get("scheme"), str)):
        vectors = cache.get("inputVectors")
        found = vectors if (isinstance(vectors, dict) and isinstance(vectors.get("model"), str)
                            and isinstance(vectors.get("scheme"), str)) else None
        if found is None and isinstance(cache.get("pages"), dict):
            entry = next((e for e in cache["pages"].values()
                          if isinstance(e, dict) and isinstance(e.get("model"), str) and isinstance(e.get("inputScheme"), str)), None)
            found = {"model": entry["model"], "scheme": entry["inputScheme"], "modelDigest": entry.get("modelDigest")} if entry else None
    if found is None:
        return None
    options = found.get("options")
    prompt = found.get("promptProfile")
    if prompt is None and isinstance(options, dict):
        prompt = options.get("promptProfile")
    prompt = profiles.prompt_of(prompt if isinstance(prompt, dict) else None)
    if input_scheme(prompt) != found["scheme"]:
        # The recorded prefixes do not produce the recorded scheme (a cache from before profiles has none):
        # only the raw namespace can be reconstructed.
        if found["scheme"] != INPUT_SCHEME:
            return None
        prompt = profiles.prompt_of(None)
    return {"model": found["model"], "scheme": found["scheme"], "modelDigest": found.get("modelDigest"), "prompt": prompt}


def _page_list(vault):
    wiki = vault / "wiki"
    if wiki.is_symlink() or not wiki.is_dir():
        raise FileNotFoundError(f"wiki directory is missing or symlinked: {wiki}")
    return [path for path in sorted(wiki.rglob("*"))
            if path.is_file() and path.name.casefold().endswith(".md") and _INDEX.eligible(path, vault)]


def _load_cache(path):
    if not path.exists():
        return {"version": CACHE_VERSION, "pages": {}}
    if path.is_symlink():
        raise ValueError("refusing symlinked semantic cache")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION or not isinstance(data.get("pages"), dict):
        raise ValueError("unsupported or malformed semantic cache")
    return data


def publish_cache(vault, data, output=DEFAULT_CACHE, *, expected_identity=_UNSET, verify_sources=False):
    vault = Path(vault).resolve()
    output = _INDEX.safe_output(vault, output)
    if expected_identity is _UNSET:
        expected_identity = _INDEX.output_identity(output)
    temp_name = _INDEX.unique_temp_name(output.name)
    if output.is_symlink():
        raise ValueError("refusing symlinked semantic cache output")
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    parent_fd, parent_path = _INDEX.open_output_parent(vault, output)
    made_temp = False
    identity = None
    try:
        _INDEX.remove_stale_temps(parent_fd, output.name)
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o666, dir_fd=parent_fd)
        made_temp = True
        stat = os.fstat(fd)
        identity = (stat.st_dev, stat.st_ino)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        actual = os.stat(parent_path, follow_symlinks=False)
        opened = os.fstat(parent_fd)
        if (actual.st_dev, actual.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError("semantic cache parent changed during build")
        try:
            current = os.stat(output.name, dir_fd=parent_fd, follow_symlinks=False)
            current_identity = (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
        except FileNotFoundError:
            current_identity = None
        if current_identity != expected_identity:
            raise ValueError("semantic cache changed during build; refusing concurrent replacement")
        if verify_sources:
            for relative, entry in data["pages"].items():
                source = vault / relative
                if (not _INDEX.eligible(source, vault)
                        or sha256(projection.read_source(source)) != entry["contentHash"]):
                    raise ValueError("semantic source changed before publication")
        os.replace(temp_name, output.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
    except BaseException:
        if made_temp:
            try:
                current = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                if identity == (current.st_dev, current.st_ino):
                    os.unlink(temp_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(parent_fd)


def document_chunks(rel, source, vectors, max_chars, target_chars):
    """Group projected inputs, but bind evidence to original source characters."""
    items = semantic_chunks(rel, projection.current(source), vectors, max_chars, target_chars)
    for item in items:
        item["sourceHash"] = sha256(source[item["start"]:item["end"]])
    return items


def valid_vector(vector, dimension=None):
    return (isinstance(vector, list) and 0 < len(vector) <= 16384
            and (dimension is None or len(vector) == dimension)
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in vector))


def input_vector_cache(cache):
    """Validate the whole exact-input namespace before considering any reuse."""
    entry = cache.get("inputVectors", {})
    if (not isinstance(entry, dict) or entry.get("version") != 1
            or not isinstance(entry.get("modelDigest"), str) or not entry["modelDigest"]
            or type(entry.get("dimension")) is not int or not 0 < entry["dimension"] <= 16384
            or not isinstance(entry.get("vectors"), dict)):
        return {}
    if any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key)
           or not valid_vector(vector, entry["dimension"]) for key, vector in entry["vectors"].items()):
        return {}
    return entry


COVERAGE_HEAD_BYTES = 4 << 20
_HASH = re.compile(r"[0-9a-f]{64}")


def _head_value(path, key):
    """Decode one top-level map that sorts ahead of the vector maps, from a bounded prefix; None if absent.

    Never parses the whole cache: ``buildStats``, ``coverage`` and ``identity`` precede ``inputVectors``/``pages``
    (``sort_keys``) and the first two are small."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            head = stream.read(COVERAGE_HEAD_BYTES).decode("utf-8", errors="ignore")
        marker = head.find(f'"{key}":') if head.startswith('{"buildStats":') else -1
        if marker < 0:
            return None
        value, _ = json.JSONDecoder().raw_decode(head, marker + len(key) + 3)
    except (OSError, ValueError):
        return None
    return value


def read_coverage(path):
    """Return {page: contentHash} for the cached pages, or None when coverage is unknown.

    Current caches carry a ``coverage`` map that sorts ahead of every vector map, so a bounded
    prefix read suffices. A cache without it (written before the header, or damaged) is never
    parsed in full: doctor runs this on every call, including session start under a short
    deadline, and a legacy cache can be hundreds of MiB. Its coverage stays unknown until the
    next build rewrites it. Never validates vectors or contacts any service."""
    value = _head_value(path, "coverage")
    return value if (isinstance(value, dict) and all(
        isinstance(rel, str) and isinstance(h, str) and _HASH.fullmatch(h) for rel, h in value.items())) else None


def read_identity(path):
    """``cache_identity`` of a cache from its bounded prefix, or None (no ``identity`` map: legacy or damaged)."""
    value = _head_value(path, "identity")
    return cache_identity({"identity": value}) if isinstance(value, dict) else None


def _remove_leftover(path):
    """Delete a work cache that is no longer needed (never the served one); a missing file is fine.

    Returns whether a file was removed."""
    try:
        if not path.is_symlink():
            path.unlink()
            return True
    except OSError:
        pass
    return False


def discard_migration(vault):
    """Delete the half-finished migration cache (``chunks.next.json``) of a served cache that is current again.

    Returns whether a file was removed."""
    return _remove_leftover(_INDEX.safe_output(Path(vault).resolve(), NEXT_CACHE))


def build(vault, endpoint, model, timeout=8.0, max_chars=1800, target_chars=1000,
          output=DEFAULT_CACHE, batch_size=DEFAULT_BATCH_SIZE, batch_timeout=DEFAULT_BATCH_TIMEOUT,
          batch_chars=DEFAULT_BATCH_CHARS, prompt=None, should_stop=None):
    """Build explicitly; missing service removes stale changed entries and defers them.

    ``timeout`` bounds the model-identity checks; each embedding request has ``batch_timeout``.
    ``deferred`` lists the deferred paths; ``deferredReasons`` maps each to its reason.
    ``prompt`` is a profile (``{query, document}``) whose document prefix is sent with every unit and whose
    digest is part of the cache namespace. A build for another model or scheme than the default cache holds
    migrates (see the module docstring): ``migration`` in the result is None, ``in-progress`` (published to
    ``chunks.next.json``, old cache still serving) or ``complete`` (switched).
    ``should_stop`` is called before each embedding request; once it is true no further request is sent, the
    remaining pages are deferred as ``stopped`` and the progress is published as for any deferral
    (``stopped`` in the result)."""
    vault = Path(vault).resolve()
    endpoint = local_endpoint(endpoint)
    if not isinstance(model, str) or not model.strip():
        raise ValueError("an explicit installed model name is required")
    if max_chars < 64 or target_chars < 1 or target_chars > max_chars:
        raise ValueError("invalid chunk size settings")
    if batch_size < 1 or batch_chars < 1 or not batch_timeout > 0:
        raise ValueError("invalid embedding batch settings")
    output = _INDEX.safe_output(vault, output)
    started = time.perf_counter()
    prompt = profiles.prompt_of(prompt)
    scheme = input_scheme(prompt)
    options = _prompt_options(prompt)
    served = output
    served_identity = _INDEX.output_identity(served)
    work, migrating, initial_identity = served, False, served_identity
    old = None
    if served == _INDEX.safe_output(vault, DEFAULT_CACHE):
        # The identity header decides without parsing the cache (a legacy cache can be hundreds of MiB); only a
        # cache without one is parsed to find out what it was built for, and a migration never reads the old cache.
        held = read_identity(served)
        if held is None:
            old = _load_cache(served)
            held = cache_identity(old)
        if held and (held["model"], held["scheme"]) != (model, scheme):
            work, migrating = _INDEX.safe_output(vault, NEXT_CACHE), True
            initial_identity = _INDEX.output_identity(work)
            try:
                old = _load_cache(work)  # resumes an interrupted migration
            except (OSError, ValueError):
                old = {"version": CACHE_VERSION, "pages": {}}  # unreadable leftover: start over, replacing it
    if old is None:
        old = _load_cache(served)
    settings = _settings(max_chars, target_chars)
    try:
        digest = model_digest(endpoint, model, timeout)
    except Exception:
        digest = None
    previous_inputs = input_vector_cache(old)
    compatible = bool(digest and previous_inputs.get("model") == model
                      and previous_inputs.get("modelDigest") == digest
                      and previous_inputs.get("scheme") == scheme
                      and previous_inputs.get("options") == options)
    pool = dict(previous_inputs["vectors"]) if compatible else {}
    dimension = previous_inputs["dimension"] if compatible else None
    embedded_inputs = embedded_chars = reused_inputs = embed_requests = 0
    existing = old["pages"]
    pages = {}
    changed = []
    indexed_pages = set()
    reused_pages = set()
    source_text = {}
    for path in _page_list(vault):
        rel = path.relative_to(vault).as_posix()
        text = projection.read_source(path)
        source_text[rel] = text
        content_hash = sha256(text)
        prior = existing.get(rel)
        identity_ok = (isinstance(prior, dict) and prior.get("model") == model
                       and bool(prior.get("modelDigest")) and (digest is None or prior.get("modelDigest") == digest)
                       and prior.get("inputScheme") == scheme)
        inputs = [unit["text"] for unit in text_units(projection.current(text), max_chars)]
        hashes = [sha256(value) for value in inputs]
        # Unknown installed identity permits retaining unchanged evidence on disk,
        # not inference or compatible reuse. Search independently verifies digest.
        populated = (compatible and isinstance(prior, dict) and prior.get("inputScheme") == scheme
                     and prior.get("inputHashes") == hashes and all(h in pool for h in hashes))
        if (identity_ok and prior.get("contentHash") == content_hash and prior.get("settings") == settings
                and (populated or digest is None)):
            pages[rel] = ({**prior, "chunks": document_chunks(rel, text, [pool[h] for h in hashes], max_chars, target_chars)}
                          if populated else prior)
            reused_pages.add(rel)
            if populated:
                reused_inputs += len(hashes)
        else:
            changed.append(rel)
    deferred = {}

    def counted(count, chars):
        nonlocal embedded_inputs, embedded_chars, embed_requests
        embedded_inputs += count
        embedded_chars += chars
        embed_requests += 1

    stopped = False
    for rel in changed:
        try:
            if stopped:
                raise Stopped("stopped: the caller ended the build")
            units = text_units(projection.current(source_text[rel]), max_chars)
            inputs = [unit["text"] for unit in units]
            hashes = [sha256(value) for value in inputs]
            if not digest:
                raise Deferral("unverified-model: installed model identity could not be verified")
            missing = {sha256(value): value for value in inputs if sha256(value) not in pool}
            reused_inputs += len(hashes) - len(missing)
            if missing:
                new_vectors, dimension = embed_in_batches(
                    [prompt["document"] + value for value in missing.values()], endpoint, model, batch_size, batch_chars, batch_timeout,
                    dimension, counted, should_stop)
                pool.update(zip(missing, new_vectors))
            vectors = [pool[key] for key in hashes]
            items = document_chunks(rel, source_text[rel], vectors, max_chars, target_chars)
        except Deferral as exc:
            stopped = stopped or isinstance(exc, Stopped)
            deferred[rel] = exc.reason
            continue
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            deferred[rel] = f"page-error: {type(exc).__name__}"
            continue
        pages[rel] = {"contentHash": sha256(source_text[rel]), "model": model,
                      "modelDigest": digest, "settings": settings, "chunks": items,
                      "inputScheme": scheme, "inputHashes": hashes}
        indexed_pages.add(rel)
    # Recheck sources after service calls so edits during an embedding request cannot
    # publish stale vectors. Removed, retargeted, unreadable, or concurrently changed
    # pages are omitted instead of retaining old evidence.
    current_paths = {path.relative_to(vault).as_posix(): path for path in _page_list(vault)}
    for rel, entry in list(pages.items()):
        path = current_paths.get(rel)
        try:
            if path is None or not _INDEX.eligible(path, vault):
                raise OSError("source page is no longer eligible")
            current_hash = sha256(projection.read_source(path))
            if current_hash != entry.get("contentHash"):
                raise OSError("source page changed during semantic build")
        except OSError:
            pages.pop(rel, None)
            deferred[rel] = "source-changed"
    for rel in set(current_paths) - set(source_text):
        deferred[rel] = "source-changed"
    deferred = dict(sorted(deferred.items()))
    # Omitted pages are deleted; failed or racing changed pages are intentionally absent.
    if digest and model_digest(endpoint, model, timeout) != digest:
        raise ValueError("installed model identity changed during build; refusing publication")
    if digest is None and previous_inputs.get("model") == model:
        # Preserve its original identity, never relabel unavailable vectors.
        pool = previous_inputs.get("vectors", {})
        dimension = previous_inputs.get("dimension")
    reachable = {key for entry in pages.values() for key in entry.get("inputHashes", [])}
    vector_cache = {"version": 1, "model": model,
                    "modelDigest": digest or previous_inputs.get("modelDigest"),
                    "scheme": scheme if digest else previous_inputs.get("scheme"),
                    "options": options if digest else previous_inputs.get("options", {}), "dimension": dimension,
                    "vectors": {key: pool[key] for key in sorted(reachable) if key in pool}}
    stats = {"embeddedInputs": embedded_inputs, "embeddedChars": embedded_chars,
             "reusedInputs": reused_inputs, "prepublishSeconds": time.perf_counter() - started}
    result = {"version": CACHE_VERSION, "pages": pages, "inputScheme": scheme,
              "coverage": {rel: entry["contentHash"] for rel, entry in pages.items()},
              "identity": {"model": model, "modelDigest": digest, "scheme": scheme, "promptProfile": prompt},
              "inputVectors": vector_cache, "settings": settings, "buildStats": stats}
    migration = None
    if migrating and not deferred:
        # Every eligible page is indexed for the new identity: one atomic replace of the served cache, which
        # consumes the only previous cache; the work file is a leftover to delete.
        publish_cache(vault, result, served, expected_identity=served_identity, verify_sources=True)
        migration, output = "complete", served
        _remove_leftover(work)
    else:
        publish_cache(vault, result, work, expected_identity=initial_identity, verify_sources=True)
        output = work
        if migrating:
            migration = "in-progress"
        elif work == _INDEX.safe_output(vault, DEFAULT_CACHE):
            # The served cache matches the requested identity again: a half-finished migration to another is moot.
            discard_migration(vault)
    surviving_pages = set(pages)
    return {"indexed": len(indexed_pages & surviving_pages), "reused": len(reused_pages & surviving_pages),
            "deferred": list(deferred), "deferredReasons": deferred, "embedRequests": embed_requests,
            "migration": migration, "stopped": stopped, "modelDigest": digest, "cache": output, "cacheBytes": output.stat().st_size,
            "buildSeconds": time.perf_counter() - started, **stats}
