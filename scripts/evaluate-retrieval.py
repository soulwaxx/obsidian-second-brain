#!/usr/bin/env python3
"""Read-only retrieval evaluation on prepared caches and reviewed, versioned gold.

BM25 is offline by default. --live-semantic uses only an installed loopback
Ollama model; it never builds caches or installs models. Results are private
owner-run artifacts, not CI quality gates. See docs/retrieval-evaluation.md.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import time
from unittest.mock import patch

import bm25_history
from config_contract import SEMANTIC_DEFAULTS
from module_loading import load_source
import semantic_profiles as PROFILES

HERE = Path(__file__).resolve().parent
CLI = load_source("evaluation_cli", str(HERE / "obsidian-second-brain.py"))
R = CLI.RETRIEVAL_MODULE
CHUNKS = load_source("evaluation_chunks", str(HERE / "semantic-chunks.py"))
RECALL = load_source("evaluation_recall", str(HERE / "auto_recall.py"))
LABELS = {"current", "stale", "mixed", "neither", "unjudgeable"}


def digest(value):
    return hashlib.sha256(value).hexdigest()


def corpus_manifest(vault):
    return {p.relative_to(vault).as_posix(): digest(p.read_bytes())
            for p in sorted((vault / "wiki").rglob("*"))
            if p.name.casefold().endswith(".md") and CLI.INDEX_MODULE.eligible(p, vault)}


def validate_gold(gold, vault):
    vault = Path(vault).resolve()
    if (not isinstance(gold, dict) or type(gold.get("version")) is not int or gold["version"] != 1
            or not isinstance(gold.get("revision"), str) or not gold["revision"].strip()):
        raise ValueError("gold requires version 1 and a reviewed revision")
    intents = gold.get("intents")
    if not isinstance(intents, list) or not intents:
        raise ValueError("gold requires nonempty intents")
    manifest = corpus_manifest(vault)
    seen = set()
    for case in intents:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip() or case["id"] in seen:
            raise ValueError("gold requires unique stable intent IDs")
        seen.add(case["id"])
        if (not isinstance(case.get("queries"), dict) or set(case["queries"]) != {"en", "it"}
                or any(not isinstance(q, str) or not q.strip() or len(q) > R.MAX_QUERY_CHARS
                       for q in case["queries"].values())):
            raise ValueError("each intent requires paired EN/IT queries")
        if (case.get("intent") not in ("current", "historical") or case.get("split") not in ("development", "held-out")
                or not isinstance(case.get("category"), str) or not case["category"].strip()):
            raise ValueError("gold requires temporal intent, split and category")
        dates = [R.projection.date_match(case["queries"][language]) for language in ("en", "it")]
        date_scopes = [date.group() if date else None for date in dates]
        if date_scopes[0] != date_scopes[1]:
            raise ValueError("paired queries require the same ISO-date policy/scope")
        if case["intent"] == "historical" and any(not date for date in dates):
            raise ValueError("historical intent currently requires an ISO date in both queries")
        targets = case.get("targets")
        if not isinstance(targets, list) or not targets:
            raise ValueError("gold requires reviewed acceptable targets")
        paths = []
        for target in targets:
            if not isinstance(target, dict) or not isinstance(target.get("path"), str):
                raise ValueError("gold target requires a wiki-relative path")
            relative = Path(target["path"])
            path = vault / relative
            if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                    or relative.parts[0] != "wiki" or target["path"] not in manifest
                    or not CLI.INDEX_MODULE.eligible(path, vault)):
                raise ValueError("unsafe or missing gold target")
            source = path.read_bytes().decode("utf-8")
            if digest(source.encode()) != target.get("hash"):
                raise ValueError(f"gold drift: {target['path']}")
            if target["path"] in paths:
                raise ValueError("duplicate target")
            paths.append(target["path"])
            if not isinstance(target.get("evidence"), list) or not target["evidence"]:
                raise ValueError("targets require reviewed evidence spans")
            for span in target["evidence"]:
                if not isinstance(span, dict) or not isinstance(span.get("text"), str) or not span["text"].strip():
                    raise ValueError("gold requires nonempty reviewed evidence text")
                start, end = span.get("start"), span.get("end")
                if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(source)
                        or source[start:end] != span.get("text") or not isinstance(span.get("label"), str)
                        or span["label"] not in LABELS
                        or type(span.get("supportsAnswer")) is not bool):
                    raise ValueError(f"gold evidence drift or invalid judgment: {target['path']}")
        canonical = case.get("canonicalPages", [])
        if not isinstance(canonical, list) or any(not isinstance(p, str) for p in canonical) or not set(canonical) <= set(paths):
            raise ValueError("canonical pages must also be acceptable targets")
        required = case.get("requiredPages", [])
        if (not isinstance(required, list) or any(not isinstance(p, str) for p in required)
                or len(set(required)) != len(required) or len(required) == 1 or not set(required) <= set(paths)):
            raise ValueError("required pages must be two or more distinct acceptable targets")


def page_metrics(results, acceptable, ks, cutoff):
    pages = [r["path"] for r in results]
    targets = set(acceptable)
    metrics = {}
    for k in ks:
        found = len(set(pages[:k]) & targets)
        metrics[f"hit@{k}"] = int(found > 0)
        metrics[f"recall@{k}"] = found / len(targets)
    rank = next((i for i, p in enumerate(pages[:cutoff], 1) if p in targets), None)
    metrics[f"mrr@{cutoff}"] = 1 / rank if rank else 0
    return metrics


def required_metrics(results, required, ks):
    """Multi-page intents: every required page must appear within the first k."""
    if not required:
        return None
    pages = [r["path"] for r in results]
    return {f"allRequired@{k}": int(set(required) <= set(pages[:k])) for k in ks}


def combine_labels(labels):
    if not labels:
        return "unjudgeable"
    if "unjudgeable" in labels:
        return "unjudgeable"
    if "mixed" in labels or {"current", "stale"} <= set(labels):
        return "mixed"
    for label in ["current", "stale", "neither"]:
        if label in labels:
            return label
    return "unjudgeable"


def span_bounds(source, span):
    """Return the non-whitespace bounds of this span in the selected view."""
    text = source[span["start"]:span["end"]]
    if not text.strip():
        return None
    return (span["start"] + len(text) - len(text.lstrip()),
            span["start"] + len(text.rstrip()))


def judged_context(source, start, end, spans):
    """A fact substring does not judge the rest of an exposed/source passage."""
    intervals, labels = [], []
    for span in spans:
        left, right = max(start, span["start"]), min(end, span["end"])
        if left >= right:
            continue
        intervals.append((left, right))
        if not source[left:right].strip():
            continue
        bounds = span_bounds(source, span)
        if bounds is None:
            continue
        trimmed_start, trimmed_end = bounds
        if span["label"] == "neither" or start <= trimmed_start <= trimmed_end <= end:
            labels.append(span["label"])
        else:
            labels.append("unjudgeable")  # Truncated factual/temporal context.
    cursor = start
    for left, right in sorted(intervals):
        if source[cursor:left].strip():
            labels.append("unjudgeable")
        cursor = max(cursor, right)
    if source[cursor:end].strip():
        labels.append("unjudgeable")
    return combine_labels(labels)


def supported_answer(case, label, spans):
    """Human judgments, not substring heuristics, determine usefulness. A
    current substring in mixed/unjudgeable context does not establish KU."""
    supporting = any(s["supportsAnswer"] and s["label"] in {"current", "stale", "mixed"} for s in spans)
    reviewed_history = any(s["supportsAnswer"] and s["label"] == "mixed" for s in spans)
    return supporting and (label in {"current", "stale", "mixed"} if case["intent"] == "historical"
                           else label == "current" or (label == "mixed" and reviewed_history))


def _hit(answers, labels):
    return 1 if any(answers) else None if "unjudgeable" in labels else 0


def evidence_metrics(results, case, vault):
    targets = {t["path"]: t for t in case["targets"]}
    full, exposed, answers = [], [], []
    # Whole returned span in the query's view: what a span read would show,
    # independent of the excerpt budget. Kept apart from exposed evidence.
    span_labels, span_answers = [], []
    for result in results:
        target = targets.get(result["path"])
        if not target:
            full.append("unjudgeable")
            exposed.append("unjudgeable")
            answers.append(False)
            span_labels.append("unjudgeable")
            span_answers.append(False)
            continue
        source = (vault / result["path"]).read_bytes().decode("utf-8")
        ref = result.get("readRef")
        if (isinstance(ref, dict) and ref.get("page") == result["path"]
                and ref.get("expectedHash") == digest(source.encode("utf-8"))
                and ref.get("view") == ("raw" if R.projection.date_match(case["queries"]["en"]) else "current")
                and type(ref.get("start")) is int and type(ref.get("end")) is int
                and 0 <= ref["start"] <= ref["end"] <= len(source)):
            start, end = ref["start"], ref["end"]
        elif "charStart" in result:
            start, end = result["charStart"], result["charEnd"]
        else:
            lines = CLI.READS_MODULE._lines(source)
            first, last = result["lineStart"], result["lineEnd"]
            if not 1 <= first <= last <= len(lines):
                raise ValueError("invalid or stale evidence line span")
            start, end = lines[first - 1][0], lines[last - 1][1]
        spans = target["evidence"]
        view = CLI.INDEX_MODULE.projection.view(source, case["queries"]["en"])
        visible_start, window_end = result.get("excerptStart", start), result.get("excerptEnd", end)
        if (type(visible_start) is not int or type(window_end) is not int
                or not start <= visible_start <= window_end <= end
                or ("excerptStart" in result) != ("excerptEnd" in result)):
            raise ValueError("invalid or stale excerpt span")
        expected, visible_end = CLI.INDEX_MODULE.projection.render_span(view, visible_start, window_end)
        # Bind exposure to this occurrence's coordinates, not a matching copy
        # elsewhere in the excerpt. Unknown rendering cannot establish KU.
        visible = [s for s in spans if (bounds := span_bounds(view, s)) is not None
                   and visible_start <= bounds[0] and bounds[1] <= visible_end
                   and " ".join(view[s["start"]:s["end"]].split()) in result["excerpt"]] if expected == result["excerpt"] else []
        full.append(judged_context(source, start, end, target["evidence"]))
        exposed.append(judged_context(view, visible_start, visible_end, target["evidence"]) if expected == result["excerpt"] else "unjudgeable")
        answers.append(supported_answer(case, exposed[-1], visible))
        inside = [s for s in spans if (bounds := span_bounds(view, s)) is not None
                  and start <= bounds[0] and bounds[1] <= end]
        span_labels.append(judged_context(view, start, end, spans))
        span_answers.append(supported_answer(case, span_labels[-1], inside))
    stale = next((i for i, label in enumerate(exposed) if label == "stale"), None)
    mixed = next((i for i, label in enumerate(exposed) if label == "mixed"), None)
    current = next((i for i, label in enumerate(exposed) if label == "current"), None)
    return {"fullSpanLabels": full, "exposedLabels": exposed,
            "ku@1": (None if exposed and exposed[0] == "unjudgeable" else int(bool(answers and answers[0]))) if case["intent"] == "current" else None,
            "answerHit": _hit(answers, exposed),
            "fullSpanKu@1": (None if span_labels and span_labels[0] == "unjudgeable" else int(bool(span_answers and span_answers[0]))) if case["intent"] == "current" else None,
            "fullSpanAnswerHit": _hit(span_answers, span_labels),
            "staleBeforeCurrent": stale is not None and (current is None or stale < current),
            "mixedBeforeCurrent": mixed is not None and (current is None or mixed < current)}


def recall_metrics(vault, cases, *, max_results=3, token_budget=2000, deadline=10):
    """Measure actual offline recall, distinguishing failures from silence.

    Cases contain id, query and acceptablePages (empty means expected silence).
    This separate opt-in measurement does not relax the positive gold schema.
    """
    rows = []
    for case in cases:
        query, acceptable = case["query"], case["acceptablePages"]
        if (not isinstance(case.get("id"), str) or not case["id"].strip()
                or not isinstance(query, str) or not query.strip() or not isinstance(acceptable, list)
                or any(not isinstance(p, str) or not p.startswith("wiki/") or ".." in Path(p).parts
                       for p in acceptable)):
            raise ValueError("recall case requires a nonempty query and acceptablePages list")
        observed = {}

        class CapturedCLI:
            search_lifecycle = CLI.search_lifecycle
            recall_snapshot_state = staticmethod(CLI.recall_snapshot_state)
            recall_terminal_item = staticmethod(CLI.recall_terminal_item)

            @staticmethod
            def search(*args, **kwargs):
                try:
                    response = CLI.search(*args, **kwargs)
                    observed["response"] = response
                    return response
                except BaseException:
                    observed["failed"] = True
                    raise

        original_format = RECALL.format_recall

        def captured_format(*args, **kwargs):
            value = original_format(*args, **kwargs)
            observed["formatted"] = True
            observed.setdefault("formattedTexts", []).append(value)
            return value

        outcome = {}
        try:
            with patch.object(RECALL, "load_source", return_value=CapturedCLI), \
                    patch.object(RECALL, "format_recall", side_effect=captured_format):
                text = RECALL.recall(Path(vault).resolve(), query, max_results, token_budget, deadline=deadline, outcome=outcome)
        except BaseException:
            text = None
            observed["failed"] = True
        response = observed.get("response")
        valid = (outcome.get("status") == "completed" and not observed.get("failed") and observed.get("formatted") and isinstance(response, dict)
                 and response.get("freshness") in RECALL.FRESH and not response.get("retrievalPending")
                 and not (response.get("fallback") == "navigation" and
                          response.get("reason", "").startswith("retrieval unavailable")))
        # Judge the actual completed format call; never duplicate runtime selection.
        try:
            formatted = observed.get("formattedTexts", [])
            valid = valid and ((text in formatted) if text is not None
                               else bool(formatted) and all(value is None for value in formatted))
            refs = [json.loads(line.strip()[len("readRef: "):]) for line in text.splitlines()
                    if line.strip().startswith("readRef: ")] if text else []
            pages = [ref["page"] for ref in refs]
        except (ValueError, KeyError, TypeError, AttributeError):
            valid, pages = False, []
        if valid and text and not pages:
            valid = False
        hits = bool(set(pages) & set(acceptable)) if valid else None
        rows.append({"id": case["id"], "status": "ok" if valid else "failed",
                     "expected": "relevant" if acceptable else "silence", "pages": pages if valid else None,
                     "silence": not bool(text) if valid else None,
                     "relevantHit": hits if acceptable else None,
                     "falsePositive": bool(pages) if valid and not acceptable else None,
                     "wrongPageInjection": bool(set(pages) - set(acceptable)) if valid else None})
    valid_rows = [r for r in rows if r["status"] == "ok"]
    negatives = [r for r in valid_rows if r["expected"] == "silence"]
    positives = [r for r in valid_rows if r["expected"] == "relevant"]
    return {"cases": rows, "summary": {"expected": len(rows), "failed": len(rows) - len(valid_rows),
            "negativeJudged": len(negatives), "falsePositive": sum(r["falsePositive"] for r in negatives),
            "negativeSilence": sum(r["silence"] for r in negatives),
            "positiveJudged": len(positives), "relevantHit": sum(r["relevantHit"] for r in positives),
            "positiveSilence": sum(r["silence"] for r in positives),
            "wrongPageInjection": sum(r["wrongPageInjection"] for r in valid_rows)}}


def paired_interval(rows, samples=2000):
    groups = {}
    for row in rows:
        groups.setdefault(row["id"], []).append(row["difference"])
    values = [statistics.mean(group) for group in groups.values()]
    if not values:
        return {"intents": 0, "mean": None, "interval95": None}
    rng = random.Random(0)
    estimates = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(samples))
    return {"intents": len(values), "mean": statistics.mean(values),
            "interval95": [estimates[int(.025 * samples)], estimates[min(samples - 1, int(.975 * samples))]]}


def revision():
    def git(*args):
        result = subprocess.run(["git", "-C", str(HERE.parent), *args], capture_output=True, text=True, check=False,
                                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
        return result.stdout.strip() if result.returncode == 0 else None
    try:
        status = git("status", "--porcelain")
        return {"commit": git("rev-parse", "HEAD"), "tree": git("rev-parse", "HEAD^{tree}"),
                "dirty": bool(status) if status is not None else None,
                "workingTreeDiffHash": digest((git("diff", "HEAD") or "").encode()),
                "scriptHashes": {p.name: digest(p.read_bytes()) for p in sorted(HERE.glob("*.py"))}}
    except OSError:
        return {"commit": None, "tree": None, "dirty": None}


def cache_provenance(vault, *, historical=False):
    result = {}
    for name in ["bm25.json", "chunks.json"]:
        path = CLI.INDEX_MODULE.safe_output(vault, Path(".vault-meta/retrieval") / name)
        if path.is_file():
            raw = path.read_bytes()
            result[name] = {"hash": digest(raw), "bytes": len(raw)}
            if name == "bm25.json" and historical:
                fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    pointer = bm25_history.read_pointer(fd, path.name)
                    bm25_history.load_sidecar(fd, path.name, pointer)
                finally:
                    os.close(fd)
                result["bm25History"] = pointer
            if name == "chunks.json":
                try:
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("semantic cache root is not an object")
                except (ValueError, UnicodeError) as exc:
                    result[name]["error"] = str(exc)
                    continue
                result[name]["settings"] = data.get("settings")
                result[name]["buildStats"] = data.get("buildStats")
                result[name]["embeddingInputScheme"] = data.get("inputScheme")
    return result


def model_metadata(endpoint, model, timeout):
    """Record only reported metadata; loopback may forward to unknown hardware."""
    result = {"quantization": "unknown", "parameterSize": "unknown", "runtimeVersion": "unknown"}
    try:
        tags = CHUNKS._request(endpoint, "/api/tags", timeout=timeout)
        for entry in tags.get("models", []):
            if CHUNKS._canonical_model_name(entry.get("name")) == CHUNKS._canonical_model_name(model):
                details = entry.get("details") or {}
                result["quantization"] = details.get("quantization_level", "unknown")
                result["parameterSize"] = details.get("parameter_size", "unknown")
        version = CHUNKS._request(endpoint, "/api/version", timeout=timeout)
        result["runtimeVersion"] = version.get("version", "unknown")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return result


def latency_distribution(values):
    if not values:
        return None
    ordered = sorted(values)
    return {"samples": len(values), "median": statistics.median(values), "min": min(values), "max": max(values),
            "p95NearestRank": ordered[max(0, math.ceil(.95 * len(values)) - 1)]}


def summarize(rows):
    summary = {}
    for language in ["en", "it"]:
        selected = [r for r in rows if r["language"] == language]
        summary[language] = {}
        for category in sorted({r["category"] for r in selected} | {"all"}):
            group = [r for r in selected if category == "all" or r["category"] == category]
            summary[language][category] = {}
            for method in sorted({m for r in group for m in r["methods"]}):
                available = [r["methods"][method]["metrics"] for r in group if method in r["methods"]]
                evidence = {}
                for key in ["ku@1", "answerHit", "fullSpanKu@1", "fullSpanAnswerHit", "staleBeforeCurrent", "mixedBeforeCurrent"]:
                    values = [r["methods"][method]["evidence"][key] for r in group
                              if method in r["methods"] and r["methods"][method]["evidence"][key] is not None]
                    evidence[key] = {"judgedQueries": len(values), "mean": statistics.mean(values) if values else None}
                required = [r["methods"][method]["requiredMetrics"] for r in group
                            if method in r["methods"] and r["methods"][method]["requiredMetrics"]]
                summary[language][category][method] = {"queries": len(available), "expected": len(group),
                    "means": {key: statistics.mean(m[key] for m in available) for key in available[0]}, "evidence": evidence,
                    "required": {"queries": len(required),
                                 "means": {key: statistics.mean(m[key] for m in required) for key in required[0]} if required else None}}
    return summary


def evaluate(vault, gold, *, live=False, model=None, endpoint="http://127.0.0.1:11434",
             timeout=8, ks=(1, 3, 10), cutoff=10, candidate_sizes=(10, 20, 50), repeats=1, condition="unspecified",
             prompt=None, answer_window=False):
    vault = Path(vault).resolve()
    if model is None:
        model = SEMANTIC_DEFAULTS["model"]
        if prompt is None:
            prompt = PROFILES.resolve_profile(SEMANTIC_DEFAULTS["promptProfile"], model)
    prompt = PROFILES.prompt_of(prompt)
    validate_gold(gold, vault)
    manifest = corpus_manifest(vault)
    historical = any(R.projection.date_match(query) for case in gold["intents"] for query in case["queries"].values())
    caches = cache_provenance(vault, historical=historical)
    if "bm25.json" not in caches:
        raise ValueError("prepared BM25 cache is required; evaluation never builds it")
    source_revision = revision()
    gold_hash = digest(json.dumps(gold, sort_keys=True).encode())
    pages, identity, error = {}, None, None
    if live:
        try:
            url = CHUNKS.local_endpoint(endpoint)
            identity = CHUNKS.model_digest(url, model, timeout=timeout)
            if not identity:
                raise ValueError("installed model digest unavailable/unverified")
            _, pages = R._valid_semantic_pages(vault, model, endpoint, timeout, None, prompt)
            if not pages:
                raise ValueError("no current compatible semantic evidence")
        except Exception as exc:
            error = str(exc)
    metadata = model_metadata(url, model, timeout) if live and identity and not error else {}
    rows = []
    for case in gold["intents"]:
        for language, query in case["queries"].items():
            lexical_latencies = []
            for _ in range(repeats):
                before = time.perf_counter()
                response = CLI.search(vault, query, 100)
                lexical_latencies.append(time.perf_counter() - before)
            if response["fallback"] == "navigation" and response.get("reason", "").startswith("retrieval unavailable"):
                raise ValueError(response["reason"])
            lexical = [(r["path"], r["score"]) for r in response["results"]]
            # CLI exposes up to 100. Fixed comparisons use at most that many;
            # full RRF uses all lexical matches, just as shipped retrieval does.
            data = CLI.INDEX_MODULE.load_index(CLI.INDEX_MODULE.state_file(vault, CLI.DEFAULT_INDEX), historical=bool(R.projection.date_match(query)))
            full_lexical = [(p, s) for p, s in CLI.INDEX_MODULE.query(data, query)
                            if CLI.INDEX_MODULE.eligible(vault / p, vault)]
            result_depth = max(cutoff, *ks)
            methods = {"bm25": response["results"][:result_depth]}
            latencies = []
            fixed_coverage = {}
            compatible_pages = 0
            semantic_status = "not-requested"
            query_error = error
            if live and R.projection.date_match(query):
                semantic_status = "lexical-date-policy"
            elif live and not error:
                try:
                    for _ in range(repeats):
                        before = time.perf_counter()
                        vector = CHUNKS.embeddings([prompt["query"] + query[:R.MAX_QUERY_CHARS]], url, model, timeout)[0]
                        if not any(vector):
                            raise ValueError("zero query embedding")
                        semantic = R.score_semantic_pages(pages, vector, vault)
                        latencies.append(time.perf_counter() - before)
                    if not semantic:
                        raise ValueError("query vector has no compatible current semantic candidates")
                    compatible = {path: [chunk for chunk in chunks if len(chunk["vector"]) == len(vector)]
                                  for path, chunks in pages.items()}
                    compatible_pages = sum(bool(chunks) for chunks in compatible.values())
                    covered_pages = set()
                    for path, chunks in compatible.items():
                        if not chunks or path not in manifest:
                            continue
                        source = CHUNKS.projection.read_source(vault / path)
                        settings = caches["chunks.json"].get("settings") or {}
                        units = CHUNKS.text_units(CHUNKS.projection.current(source), settings.get("maxChars", 1800))
                        if all(any(chunk["start"] <= unit["start"] and chunk["end"] >= unit["end"]
                                       for chunk in chunks) for unit in units):
                            covered_pages.add(path)
                    semantic_status = "complete" if covered_pages == set(manifest) else "partial"
                    def rendered(lex, sem):
                        output = R.hybrid_results(query, data, vault, lex, endpoint, model, timeout, result_depth,
                                                  semantic=sem, scored={p for p, chunks in compatible.items() if chunks},
                                                  answer_window=answer_window)
                        return [{**r, "path": r["page"], "charStart": r["start"], "charEnd": r["end"]} for r in output]
                    methods["rrf"] = rendered(full_lexical, semantic)
                    methods["semantic-only"] = rendered([], semantic)
                    for size in candidate_sizes:
                        requested = lexical[:size]
                        selected = {p: pages[p] for p, _ in requested if p in pages}
                        fixed_semantic = R.score_semantic_pages(selected, vector, vault)
                        scored_pages = {p for p, *_ in fixed_semantic}
                        fixed = [(p, score) for p, score in requested if p in scored_pages]
                        fixed_coverage[size] = {"requestedCandidates": len(requested), "withCompatibleVectors": len(fixed)}
                        methods[f"fixed-rrf-{size}"] = rendered(fixed, fixed_semantic)
                        methods[f"fixed-cosine-{size}"] = rendered([], fixed_semantic)
                except Exception as exc:
                    semantic_status, query_error = "failed", str(exc)
                    methods = {"bm25": methods["bm25"]}
            elif live:
                semantic_status = "unavailable"
            acceptable = [t["path"] for t in case["targets"]]
            scored = {name: {"results": result, "metrics": page_metrics(result, acceptable, ks, cutoff),
                             "canonicalMetrics": page_metrics(result, case.get("canonicalPages") or acceptable, ks, cutoff),
                             "requiredMetrics": required_metrics(result, case.get("requiredPages"), ks),
                             "evidence": evidence_metrics(result[:cutoff], case, vault)} for name, result in methods.items()}
            freshness = response["freshness"]
            # This evaluator already hashes the entire frozen corpus at both ends.
            if freshness == "current-by-stat" and data["sourceHashes"] == manifest:
                freshness = "current-by-hash"
            rows.append({"id": case["id"], "language": language, "category": case["category"], "split": case["split"],
                         "intent": case["intent"], "query": query, "methods": scored,
                         "candidateCoverage": page_metrics(response["results"], acceptable, candidate_sizes, cutoff),
                         "semanticStatus": semantic_status, "error": query_error, "freshness": freshness,
                         "latencySeconds": latencies, "bm25LatencySeconds": lexical_latencies,
                         "fixedSemanticCoverage": fixed_coverage,
                         "compatibleSemanticPages": compatible_pages,
                         "latencyDistributions": {"bm25": latency_distribution(lexical_latencies),
                             "queryEmbeddingAndCandidateScoring": latency_distribution(latencies)},
                         "condition": condition})
    if corpus_manifest(vault) != manifest or cache_provenance(vault, historical=historical) != caches:
        raise ValueError("corpus/cache drift during evaluation; results are not comparable")
    if digest(json.dumps(gold, sort_keys=True).encode()) != gold_hash or revision().get("scriptHashes") != source_revision.get("scriptHashes"):
        raise ValueError("gold/source-code drift during evaluation; results are not comparable")
    if live and identity and CHUNKS.model_digest(url, model, timeout) != identity:
        raise ValueError("installed model identity drift during evaluation")
    summary = summarize(rows)
    comparisons = {}
    for method in sorted({m for r in rows for m in r["methods"]} - {"bm25"}):
        for language in ["en", "it", "paired-intents"]:
            differences = [{"id": r["id"], "difference": r["methods"][method]["metrics"][f"mrr@{cutoff}"]
                           - r["methods"]["bm25"]["metrics"][f"mrr@{cutoff}"]} for r in rows
                           if method in r["methods"] and (language == "paired-intents" or r["language"] == language)]
            comparisons[f"{method}-minus-bm25/{language}"] = {"perQuery": differences, **paired_interval(differences)}
    for size in candidate_sizes:
        left, right = f"fixed-cosine-{size}", f"fixed-rrf-{size}"
        differences = [{"id": r["id"], "language": r["language"],
                        "difference": r["methods"][left]["metrics"][f"mrr@{cutoff}"]
                        - r["methods"][right]["metrics"][f"mrr@{cutoff}"]} for r in rows
                       if left in r["methods"] and right in r["methods"]]
        comparisons[f"{left}-minus-{right}/paired-intents"] = {"perQuery": differences, **paired_interval(differences)}
    return {"version": 1, "qualityGate": "none: owner-reviewed judgments and gate required",
            "provenance": {"source": source_revision, "pythonVersion": sys.version, "corpusManifest": manifest,
                "corpusManifestHash": digest(json.dumps(manifest, sort_keys=True).encode()),
                "goldHash": gold_hash, "goldRevision": gold["revision"],
                "model": model if live else None, "modelDigest": identity, "quantization": metadata.get("quantization", "unknown"),
                "runtime": "Ollama" if live else None, "runtimeMetadata": metadata, "hardware": "unknown", "caches": caches,
                "excerptPolicy": "answer-window-v2" if answer_window else "prefix",
                "queryInputScheme": "raw-query-v1", "projectionScheme": CLI.INDEX_MODULE.projection.SCHEME,
                "latencyScope": "BM25 includes CLI freshness checks; semantic timings cover query inference and candidate scoring, not initial cache validation or end-to-end hybrid display",
                "semanticPages": len(pages), "eligiblePages": len(manifest), "candidateSizes": candidate_sizes,
                "cutoff": cutoff, "ks": ks, "condition": condition, "repeats": repeats,
                "actualModes": sorted({m for r in rows for m in r["methods"]})},
            "queries": rows, "summary": summary, "pairedDifferences": comparisons,
            "summaryBySplit": {split: summarize([r for r in rows if r["split"] == split]) for split in sorted({r["split"] for r in rows})}}


def compare_reports(baseline, candidate, method="rrf", split="held-out", vary="model"):
    """Internal scorer for isolated reports; never promotes a default.

    ``vary`` names the single factor allowed to differ: ``model`` (chunk
    settings fixed) or ``chunk-settings`` (verified model digest fixed, chunk
    settings must differ). Labels/projection/input schemes/corpus/candidates
    must already be frozen. Incomplete live runs cannot enter a comparison.
    """
    if vary not in {"model", "chunk-settings"}:
        raise ValueError("vary must be model or chunk-settings")
    left, right = baseline["provenance"], candidate["provenance"]
    if any(not p.get("modelDigest") or not p["caches"].get("chunks.json", {}).get("embeddingInputScheme") for p in [left, right]):
        raise ValueError("unverified identities/inputs are not comparable")
    for key in ["goldHash", "corpusManifestHash", "queryInputScheme", "projectionScheme", "cutoff", "candidateSizes"]:
        if left.get(key) != right.get(key):
            raise ValueError(f"reports are not comparable: {key}")
    if left.get("excerptPolicy", "prefix") != right.get("excerptPolicy", "prefix"):
        raise ValueError("reports are not comparable: excerptPolicy")
    fixed = ["embeddingInputScheme"] + (["settings"] if vary == "model" else [])
    for key in fixed:
        if left["caches"].get("chunks.json", {}).get(key) != right["caches"].get("chunks.json", {}).get(key):
            raise ValueError(f"reports are not comparable: {key}")
    if vary == "chunk-settings":
        if left["modelDigest"] != right["modelDigest"] or left.get("model") != right.get("model"):
            raise ValueError("reports are not comparable: model")
        if left["caches"]["chunks.json"].get("settings") == right["caches"]["chunks.json"].get("settings"):
            raise ValueError("chunk-settings comparison requires differing settings")
    if left["source"].get("scriptHashes") != right["source"].get("scriptHashes"):
        raise ValueError("reports are not comparable: source scripts changed")
    lrows = {(r["id"], r["language"]): r for r in baseline["queries"] if r["split"] == split}
    rrows = {(r["id"], r["language"]): r for r in candidate["queries"] if r["split"] == split}
    if not lrows or set(lrows) != set(rrows):
        raise ValueError("reports require identical nonempty reviewed split/pairs")
    differences = []
    regressions = []
    unjudgeable = []
    evidence_changes = []
    metric = f"mrr@{left['cutoff']}"
    for key, old in lrows.items():
        new = rrows[key]
        for row in [old, new]:
            if (row["semanticStatus"] not in {"complete", "lexical-date-policy"} or row.get("error")
                    or row.get("freshness") != "current-by-hash"):
                raise ValueError("failed/unavailable/partial runs are not comparable")
        actual_method = "bm25" if old["semanticStatus"] == "lexical-date-policy" else method
        if actual_method not in old["methods"] or actual_method not in new["methods"]:
            raise ValueError("requested comparison method missing")
        old_result, new_result = old["methods"][actual_method], new["methods"][actual_method]
        differences.append({"id": key[0], "language": key[1],
                            "difference": new_result["metrics"][metric] - old_result["metrics"][metric]})
        changed = {name: [old_result["evidence"].get(name), new_result["evidence"].get(name)]
                   for name in ["answerHit", "fullSpanAnswerHit"]
                   if old_result["evidence"].get(name) != new_result["evidence"].get(name)}
        if changed:
            evidence_changes.append({"id": key[0], "language": key[1], **changed})
        if old["intent"] == "current":
            before, after = old_result["evidence"], new_result["evidence"]
            if before["ku@1"] is None or after["ku@1"] is None:
                unjudgeable.append({"id": key[0], "language": key[1]})
            stale_before = bool(before["exposedLabels"] and (before["exposedLabels"][0] == "stale"
                                or (before["exposedLabels"][0] == "mixed" and not before["ku@1"])))
            stale_after = bool(after["exposedLabels"] and (after["exposedLabels"][0] == "stale"
                               or (after["exposedLabels"][0] == "mixed" and not after["ku@1"])))
            if (before["ku@1"] or 0) > (after["ku@1"] or 0) or (stale_after and not stale_before):
                regressions.append({"id": key[0], "language": key[1], "newStaleTop1": stale_after and not stale_before,
                                    "baseline": before, "candidate": after})
    return {"split": split, "method": method, "vary": vary, "metric": metric, "perQuery": differences,
            "evidenceChanges": evidence_changes,
            "paired": {lang: paired_interval([r for r in differences if lang == "paired-intents" or r["language"] == lang])
                       for lang in ["en", "it", "paired-intents"]},
            "temporalRegressions": regressions, "unjudgeableTemporalCases": unjudgeable, "recommendation": "owner review required; no automatic model/fusion promotion",
            "latencyComparable": left.get("condition") == right.get("condition") == "warm"
                                 and left.get("latencyScope") == right.get("latencyScope")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--gold", required=True, type=Path)
    parser.add_argument("--live-semantic", action="store_true")
    parser.add_argument("--answer-window", action="store_true", help="use search's opt-in semantic excerpt policy")
    parser.add_argument("--config", help="config JSON path whose features.semantic supplies the model, URL, timeout and prompt profile defaults")
    parser.add_argument("--ollama-model", help=f"default: features.semantic.model ({SEMANTIC_DEFAULTS['model']})")
    parser.add_argument("--ollama-url", help="default: features.semantic.ollamaUrl (http://127.0.0.1:11434)")
    parser.add_argument("--prompt-profile", choices=PROFILES.PROFILE_NAMES, help="default: features.semantic.promptProfile (auto)")
    parser.add_argument("--timeout", type=float, help="default: features.semantic.queryTimeout (8)")
    parser.add_argument("--cutoff", type=int, default=10)
    parser.add_argument("--candidate-sizes", type=int, nargs="+", default=[10, 20, 50])
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--condition", choices=["cold", "warm", "unspecified"], default="unspecified",
                        help="owner-established condition; command never flushes host/model caches")
    args = parser.parse_args()
    if not 1 <= args.cutoff <= 100 or args.repeats < 1 or any(not 1 <= n <= 100 for n in args.candidate_sizes):
        parser.error("cutoff/candidates must be 1–100 and repeats positive")
    try:
        gold_bytes = args.gold.read_bytes()
        config, config_error = CLI.load_config(CLI.config_path(args.config))
        options = PROFILES.resolve(CLI.semantic_settings(None if config_error else config), url=args.ollama_url,
                                   model=args.ollama_model, timeout=args.timeout, profile=args.prompt_profile)
        report = evaluate(args.vault, json.loads(gold_bytes), live=args.live_semantic, prompt=options["prompt"],
                          model=options["model"], endpoint=options["url"], timeout=options["timeout"],
                          cutoff=args.cutoff, candidate_sizes=args.candidate_sizes,
                          repeats=args.repeats, condition=args.condition, answer_window=args.answer_window)
        if args.gold.read_bytes() != gold_bytes:
            raise ValueError("gold file drift during evaluation")
        report["provenance"]["goldFileHash"] = digest(gold_bytes)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
        return int(any(r["semanticStatus"] in {"failed", "unavailable", "partial"} for r in report["queries"]))
    except (OSError, ValueError, KeyError, TypeError, CLI.ProfileError) as exc:
        parser.exit(1, f"evaluate-retrieval: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
