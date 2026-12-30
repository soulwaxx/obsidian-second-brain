#!/usr/bin/env python3
"""Rank local wiki Markdown with BM25; optionally search cached semantic chunks."""
import hashlib
import json
import math
import re
import time
import unicodedata
from pathlib import Path
import urllib.error

from module_loading import load_source
from loopback_url import open_loopback, validate_loopback_url
import semantic_profiles as _profiles
import retrieval_policy
import retrieval_reads

_index_module = load_source("bm25_index", str(Path(__file__).with_name("bm25-index.py")))
DEFAULT_INDEX = Path(".vault-meta/retrieval/bm25.json")
DEFAULT_CHUNKS = Path(".vault-meta/retrieval/chunks.json")
MAX_QUERY_CHARS = 4000
MAX_SEMANTIC_CANDIDATES = 100
RRF_K = 60
projection = _index_module.projection
HEADING = re.compile(r"(?m)^(#{2,6})\s+([^\n]+)$")


def dated_matches(data, results, query, date, vault):
    """Return exact dated notes and canonical pages with relevant dated sections."""
    query_terms = _index_module.whole_tokens(projection.ISO_DATE.sub(" ", unicodedata.normalize("NFKC", query)))
    terms = set(query_terms)
    titles = data.get("titles", {})
    texts: dict[str, str | None] = {}

    def live_text(page):
        """The page's text when it may be used, else None; read once."""
        if page not in texts:
            try:
                text = (vault / page).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = None
            texts[page] = text if text is not None and retrieval_policy.discoverable(text) else None
        return texts[page]

    matching_stems = {}
    for page, _ in results:
        stem = unicodedata.normalize("NFKC", Path(page).stem)
        if stem.endswith("-" + date.group()):
            stem_terms = _index_module.whole_tokens(stem[:-len(date.group()) - 1])
            if (stem_terms and query_terms[:len(stem_terms)] == stem_terms
                    and _index_module.eligible(vault / page, vault)
                    and live_text(page) is not None):
                matching_stems[page] = stem_terms
    most_specific_stem = max((len(stem) for stem in matching_stems.values()), default=0)
    exact = {page for page, stem in matching_stems.items() if len(stem) == most_specific_stem}
    canonical = set()
    for page, _ in results:
        if page in exact:
            continue
        title = titles.get(page, [])
        if not title or query_terms[:len(title)] != title or not _index_module.eligible(vault / page, vault):
            continue
        qualifiers = terms - set(title)
        text = live_text(page)
        if text is None:
            continue
        headings = list(HEADING.finditer(text))
        for index, heading in enumerate(headings):
            if not projection.date_match(heading.group(2)) or date.group() not in projection.normalize(heading.group(2)):
                continue
            end = len(text)
            for following in headings[index + 1:]:
                if len(following.group(1)) <= len(heading.group(1)):
                    end = following.start()
                    break
            section = text[heading.start():end]
            section_terms = set(_index_module.whole_tokens(section))
            if not qualifiers or qualifiers & section_terms:
                canonical.add(page)
                break
    return exact, canonical


def local_endpoint(value):
    return validate_loopback_url(value).rstrip("/") + "/api/embed"


def embeddings(inputs, endpoint, model, timeout):
    body = json.dumps({"model": model, "input": inputs}).encode()
    try:
        response = open_loopback(endpoint, body, timeout)
    except urllib.error.HTTPError as error:
        error.close()
        raise
    with response:
        data = json.loads(response.read().decode("utf-8"))
    vectors = data["embeddings"]
    if not isinstance(vectors, list) or len(vectors) != len(inputs):
        raise ValueError("Ollama returned an invalid embedding count")
    checked = []
    dimension = None
    for vector in vectors:
        if not isinstance(vector, list) or not vector:
            raise ValueError("Ollama returned an invalid embedding vector")
        if dimension is None:
            dimension = len(vector)
        if len(vector) != dimension or any(not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x) for x in vector):
            raise ValueError("Ollama returned malformed embedding values")
        checked.append([float(x) for x in vector])
    return checked


def _safe_cache_path(vault):
    path = _index_module.state_file(vault, DEFAULT_CHUNKS)
    if any(part.is_symlink() for part in _index_module.state_chain(vault, "retrieval")) or path.is_symlink():
        raise ValueError("semantic cache path contains a symlink")
    return path


def _chunk_module():
    return load_source("retrieve_semantic_chunks", str(Path(__file__).with_name("semantic-chunks.py")))


def _coverage(vault, chunk_module, usable, cached):
    """Count discoverable pages: indexed (usable now), stale (cached but not usable), missing (not cached)."""
    eligible = []
    for path in chunk_module._page_list(vault):
        relative = path.relative_to(vault).as_posix()
        if relative not in usable:  # a usable page was already read and found discoverable
            try:
                if not retrieval_policy.discoverable(_index_module.projection.read_source(path)):
                    continue
            except OSError:
                pass  # unreadable: still reported as not covered
        eligible.append(relative)
    return _coverage_counts(eligible, usable, cached)


def _coverage_counts(eligible, usable, cached):
    indexed = sum(1 for page in eligible if page in usable)
    stale = sum(1 for page in eligible if page not in usable and page in cached)
    return {"indexed": indexed, "total": len(eligible), "stale": stale, "missing": len(eligible) - indexed - stale}


def semantic_cache_coverage(vault):
    """Offline, read-only coverage for doctor: page content hashes against the cache; None if unknown.

    The installed model identity is not checked (that needs the service); search reports it."""
    chunk_module = _chunk_module()
    vault = Path(vault)
    cache_path = _safe_cache_path(vault)
    cached = chunk_module.read_coverage(cache_path)
    if cached is None:
        return None
    identity = chunk_module.read_identity(cache_path)
    # Only eligible pages are opened (the checks of _page_list: under wiki/, no symlink, regular file);
    # a cache key that is not one (absolute, "..", FIFO, symlink, vanished) is never opened.
    eligible = []
    usable = set()
    for path in chunk_module._page_list(vault):
        relative = path.relative_to(vault).as_posix()
        try:
            source = _index_module.projection.read_source(path)
        except OSError:
            source = None
        if source is not None and not retrieval_policy.discoverable(source):
            continue
        eligible.append(relative)
        if source is None or relative not in cached or identity is None:
            continue
        if hashlib.sha256(source.encode("utf-8")).hexdigest() == cached[relative]:
            usable.add(relative)
    return _coverage_counts(eligible, usable, cached)


def _valid_semantic_pages(vault, model, endpoint, timeout, coverage=None, prompt=None, status=None, follow_cache=False):
    """Load only well-formed vectors whose page and exact source spans are current.

    When ``coverage`` is a dict it is filled with the page counts of ``_coverage``. ``prompt`` is the prompt
    profile the caller embeds queries with (its digest is part of the cache namespace). A ``status`` dict
    receives ``model``/``prompt`` (the identity actually used to verify and to embed the query), ``reason``
    when nothing is usable (``cache-missing``, ``timeout``, ``invalid-endpoint``, ``endpoint-unavailable``, ``model-unverified``,
    ``cache-incompatible``) and ``serving`` when ``follow_cache`` switched to the cache's own identity
    because it was built for another model or profile (a pending migration keeps the old vectors in use)."""
    chunk_module = _chunk_module()
    path = _safe_cache_path(vault)
    status = {} if status is None else status
    prompt = _profiles.prompt_of(prompt)

    def report(pages, cached):
        if coverage is not None:
            try:
                coverage.update(_coverage(vault, chunk_module, pages, cached))
            except OSError:
                pass
        return chunk_module, pages
    if not path.is_file():
        status["reason"] = "cache-missing"
        return report({}, {})
    cache = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cache, dict) or cache.get("version") != chunk_module.CACHE_VERSION or not isinstance(cache.get("pages"), dict):
        raise ValueError("unsupported or malformed semantic cache")
    # Only current builds contain both the served chunks and the exact-input pool.
    held = chunk_module.cache_identity(cache)
    if (held is None or not isinstance(cache.get("inputVectors"), dict)
            or cache["inputVectors"].get("version") != 1
            or not isinstance(cache["inputVectors"].get("vectors"), dict)):
        status["reason"] = "cache-incompatible"
        return report({}, cache["pages"])
    scheme = chunk_module.input_scheme(prompt)
    if follow_cache and (held["model"], held["scheme"]) != (model, scheme):
        status["serving"] = {"model": held["model"], "configuredModel": model}
        model, prompt, scheme = held["model"], held["prompt"], held["scheme"]
    status.update({"model": model, "prompt": prompt})
    try:
        endpoint = chunk_module.local_endpoint(endpoint)
    except ValueError:
        status["reason"] = "invalid-endpoint"
        return report({}, cache["pages"])
    try:
        why = {}
        model_digest = chunk_module.model_digest(endpoint, model, timeout=timeout, why=why)
    except Exception:
        model_digest, why = None, {"reason": "endpoint-unavailable"}
    if model_digest is None:
        # Unverified identity cannot establish that cached document vectors still
        # match the installed model, even if a query embedding can be obtained.
        status["reason"] = why.get("reason") or "model-unverified"
        return report({}, cache["pages"])
    pages = {}
    for relative, entry in sorted(cache["pages"].items()):
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] != "wiki":
            continue
        source_path = vault / rel
        if (not _index_module.eligible(source_path, vault) or not isinstance(entry, dict)
                or not isinstance(entry.get("inputHashes"), list)):
            continue
        if entry.get("model") != model or entry.get("inputScheme") != scheme:
            continue
        if model_digest is not None and entry.get("modelDigest") != model_digest:
            continue
        settings = entry.get("settings")
        if (not isinstance(settings, dict) or settings.get("algorithm") != chunk_module.ALGORITHM
                or type(settings.get("maxChars")) is not int or type(settings.get("targetChars")) is not int
                or settings["maxChars"] < 64 or settings["targetChars"] < 1
                or settings["targetChars"] > settings["maxChars"]):
            continue
        try:
            source = _index_module.projection.read_source(source_path)
        except OSError:
            continue
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        if entry.get("contentHash") != digest or not isinstance(entry.get("chunks"), list):
            continue
        if not retrieval_policy.discoverable(source):
            continue
        good_chunks = []
        for chunk in entry["chunks"]:
            if not isinstance(chunk, dict):
                continue
            start, end, vector = chunk.get("start"), chunk.get("end"), chunk.get("vector")
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(source)
                    or end - start > settings["maxChars"]):
                continue
            body = source[start:end]
            if chunk.get("sourceHash") != hashlib.sha256(body.encode("utf-8")).hexdigest():
                continue
            if not isinstance(chunk.get("text"), str) or not isinstance(vector, list) or not vector:
                continue
            if len(vector) > 16384 or any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) for value in vector):
                continue
            good_chunks.append({"text": chunk["text"], "start": start, "end": end,
                                "vector": [float(value) for value in vector], "source": source,
                                "pageHash": digest, "displaySource": _index_module.projection.current(source)})
        if good_chunks:
            pages[relative] = good_chunks
    if not pages:
        status["reason"] = "cache-incompatible" if cache["pages"] else "cache-missing"
    return report(pages, cache["pages"])


def _cosine(left, right):
    if len(left) != len(right):
        return None
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if not left_norm or not right_norm:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_norm * right_norm)


def semantic_candidates(query, vault, endpoint, model, timeout, coverage=None, prompt=None, status=None, follow_cache=False, page_filter=None):
    """Return deterministic semantic chunk ranks; all failures are handled by caller.

    A ``coverage`` dict is filled from the cache before any query embedding is requested. The query is
    embedded with the query prefix of the prompt profile whose vectors the cache holds (see
    ``_valid_semantic_pages`` for ``prompt``, ``status`` and ``follow_cache``)."""
    deadline = time.monotonic() + timeout
    status = {} if status is None else status
    chunk_module, pages = _valid_semantic_pages(vault, model, endpoint, timeout, coverage, prompt, status, follow_cache)
    if not pages:
        return []
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("hybrid search deadline exceeded")
    url = chunk_module.local_endpoint(endpoint)
    query_vector = chunk_module.embeddings([status["prompt"]["query"] + query[:MAX_QUERY_CHARS]], url, status["model"], remaining)[0]
    if not any(query_vector):
        raise ValueError("Ollama returned a zero query embedding")
    scored = status["scored"] = set()
    return score_semantic_pages(pages, query_vector, vault, page_filter=page_filter, scored=scored)


def score_semantic_pages(pages, query_vector, vault, *, page_filter=None, scored=None):
    """Rank validated pages using one query vector (also used by evaluations).

    A ``scored`` set receives every page that got a similarity, including those past the candidate cap."""
    candidates = []
    for page, chunks in pages.items():
        if page_filter is not None and not page_filter(page):
            continue
        source_path = vault / page
        if not _index_module.eligible(source_path, vault):
            continue
        try:
            current_source = _index_module.projection.read_source(source_path)
        except OSError:
            continue
        if hashlib.sha256(current_source.encode("utf-8")).hexdigest() != chunks[0]["pageHash"]:
            continue
        if not retrieval_policy.discoverable(current_source):
            continue
        for chunk_index, chunk in enumerate(chunks):
            similarity = _cosine(query_vector, chunk["vector"])
            if similarity is not None:
                candidates.append((page, similarity, chunk_index, chunk))
                if scored is not None:
                    scored.add(page)
    candidates.sort(key=lambda item: (-item[1], item[0], item[2]))
    pages_seen = set()
    grouped = []
    for candidate in candidates:
        if candidate[0] in pages_seen:
            continue
        pages_seen.add(candidate[0])
        grouped.append(candidate)
        if len(grouped) >= MAX_SEMANTIC_CANDIDATES:
            break
    return grouped


def fuse_ranks(lexical, semantic, scored=None):
    """Shared shipped RRF, including its deterministic tie breakers.

    ``scored`` names the pages that have current vectors. A lexical match outside it (edited, new or deferred
    since the last semantic build) has an unknown semantic rank, not a bad one: its lexical rank stands in for
    it. None treats every page as scored. No similarity is invented: such a page keeps ``semantic_info`` None."""
    lexical_rank = {page: rank for rank, (page, _) in enumerate(lexical, 1)}
    semantic_rank = {}
    page_chunks = {}
    for rank, (page, score, chunk_index, chunk) in enumerate(semantic, 1):
        if page not in semantic_rank:
            semantic_rank[page] = (rank, score, chunk_index, chunk)
    for page in sorted(set(lexical_rank) | set(semantic_rank)):
        if page not in lexical_rank and page not in semantic_rank:
            continue
        semantic_info = semantic_rank.get(page)
        fused = (1 / (RRF_K + lexical_rank[page]) if page in lexical_rank else 0.0)
        if semantic_info:
            fused += 1 / (RRF_K + semantic_info[0])
        elif scored is not None and page not in scored:
            fused *= 2
        page_chunks[page] = (fused, semantic_info)
    ranked = sorted(page_chunks, key=lambda page: (
        -page_chunks[page][0],
        page_chunks[page][1][0] if page_chunks[page][1] else MAX_SEMANTIC_CANDIDATES + 1,
        lexical_rank.get(page, MAX_SEMANTIC_CANDIDATES + 1), page))
    return ranked, page_chunks


def coverage_note(coverage):
    note = f"Semantic coverage: {coverage['indexed']}/{coverage['total']} pages"
    if coverage["indexed"] < coverage["total"]:
        note += f" ({coverage['stale']} stale, {coverage['missing']} not indexed); rebuild with build --semantic-chunks"
    return note


def semantic_excerpt(query, source, start, end):
    """Select a candidate excerpt in one projected chunk; do not change its read span.

    ``source`` is the offset-preserving display projection of the original page.
    Return (excerpt, visible_start, visible_end), in original character coordinates.
    Ties, incomplete neighbors and oversized context retain the existing prefix.
    """
    prefix, visible_end = projection.render_span(source, start, end)
    fallback = (prefix, start, visible_end)
    if projection.date_match(query) or len(" ".join(source[start:end].split())) <= 360:
        return fallback
    # A query may ask for a metadata value without naming its key or value.
    # Do not displace any frontmatter already exposed by the prefix.
    if opening := re.match(r"\ufeff?---[ \t]*\r?\n", source):
        opening_end = opening.end()
        closing = re.search(r"(?m)^(?:---|\.\.\.)[ \t]*\r?$", source[opening_end:])
        metadata_end = opening_end + closing.start() if closing else len(source)
        if source[max(start, opening_end):min(visible_end, metadata_end)].strip():
            return fallback
    terms = {term for term in _index_module.whole_tokens(query[:MAX_QUERY_CHARS]) if len(term) >= 3}
    if not terms:
        return fallback
    chunk = source[start:end]
    boundaries = [0] + [match.end() for match in re.finditer(r"(?<=[.!?])(?=\s|$)|(?<=\n)", chunk)]
    if boundaries[-1] != len(chunk):
        boundaries.append(len(chunk))
    spans = []
    for left, right in zip(boundaries, boundaries[1:]):
        segment = chunk[left:right]
        if segment.strip():
            spans.append((left, right))
    scores = [len(terms & set(_index_module.whole_tokens(chunk[left:right]))) for left, right in spans]
    best = max(scores, default=0)
    if best < 2 or scores.count(best) != 1:
        return fallback
    index = scores.index(best)
    # A clarification can follow an intervening sentence. Keep an explicit
    # correction with the claim, or retain the prefix if the context won't fit.
    stop = index + 2
    for pos in range(stop, len(spans)):
        left, right = spans[pos]
        if re.search(r"\b(?:correction|erratum|superseded|rettifica|correzione|superato)\b",
                     chunk[left:right], re.IGNORECASE):
            stop = pos + 1
    context = spans[max(0, index - 1):stop]
    # Never isolate a claim from an adjacent sentence or a YAML value, and do
    # not guess at Markdown/code or unfinished prose boundaries.
    for left, right in context:
        text = chunk[left:right].strip()
        if (any(mark in text for mark in ("`", "~~~", "<!--"))
                or not (re.search(r"[.!?][\"')\]]*$", text)
                        or re.fullmatch(r"[\w-]+:\s+.+", text))):
            return fallback
    left, right = context[0][0], context[-1][1]
    selected = " ".join(chunk[left:right].split())
    if len(selected) > 360 or start + right <= visible_end:
        return fallback
    return selected, start + left, start + right


def semantic_display(query, chunk, answer_window):
    """Keep the verified read span intact; identify a smaller rendered window separately."""
    source = chunk.get("displaySource", chunk["source"])
    start, end = chunk["start"], chunk["end"]
    prefix = " ".join(source[start:end].split())
    if len(prefix) > 360:
        prefix = prefix[:359].rstrip() + "…"
        if answer_window:
            excerpt, left, right = semantic_excerpt(query, source, start, end)
            if excerpt != prefix:
                return {"excerpt": excerpt, "excerptStart": left, "excerptEnd": right}
    return {"excerpt": prefix}


def hybrid_results(query, data, vault, lexical, endpoint, model, timeout, limit, *, semantic=None, scored=None, answer_window=False):
    """Rank union of lexical and semantic pages with reciprocal-rank fusion.

    A caller that supplies ``semantic`` also supplies the ``scored`` pages of ``fuse_ranks``."""
    status = {"scored": scored}
    if semantic is None:
        semantic = semantic_candidates(query, vault, endpoint, model, timeout, status=status)
    ranked, page_chunks = fuse_ranks(lexical, semantic, status.get("scored"))
    lexical_rank = {page: rank for rank, (page, _) in enumerate(lexical, 1)}
    output = []
    for page in ranked:
        if len(output) >= limit:
            break
        fused, semantic_info = page_chunks[page]
        if semantic_info:
            _, similarity, _, chunk = semantic_info
            start, end = chunk["start"], chunk["end"]
            source = chunk["source"]
            if not retrieval_policy.discoverable(source):
                continue
            line_start = retrieval_reads._line(source, start)
            line_end = retrieval_reads._line(source, end - 1) if end > start else line_start
            display = semantic_display(query, chunk, answer_window)
            output.append({"page": page, "score": fused, "semanticScore": similarity,
                           "start": start, "end": end, "lineStart": line_start,
                           "lineEnd": max(line_start, line_end), **display,
                           "match": "hybrid" if page in lexical_rank else "semantic"})
        else:
            path = vault / page
            text = _index_module.projection.read_source(path)
            if not retrieval_policy.discoverable(text):
                continue
            date = projection.date_match(query)
            excerpt, line_start, line_end = _index_module.projection.excerpt(
                text, _index_module.tokens(query), historical=bool(date), iso_date=date.group() if date else None)
            lines = retrieval_reads._lines(text)
            start = lines[line_start - 1][0]
            end = lines[line_end - 1][1]
            output.append({"page": page, "score": fused, "semanticScore": None,
                           "start": start, "end": end, "lineStart": line_start, "lineEnd": line_end,
                           "excerpt": excerpt, "match": "bm25"})
    return output
