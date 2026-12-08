"""Prompt profiles for embedding models and the effective semantic settings of one call.

Some embedding models are trained with a task prefix on queries and/or documents. A profile
is the pair of prefixes (``query`` and ``document``). Both belong to the cache namespace
(``semantic-chunks.py`` ``input_scheme``), so changing a profile re-embeds instead of mixing
vector spaces. This module is pure data and functions: no I/O, no network.

Sources (checked 2026-12 against the model cards):
- ``qwen3-instruct``: Qwen3-Embedding card, ``Instruct: {task}\\nQuery:{query}``; the task text is the
  one measured in issue #97. Documents take no instruction.
- ``embeddinggemma``: EmbeddingGemma card, retrieval prompts ``task: search result | query: {content}``
  and ``title: {title | "none"} | text: {content}`` (no title is known, so ``none``).
- ``nomic-v2``: nomic-embed-text-v2-moe card, "Please use `search_query: ` before your queries/questions,
  and `search_document: ` before your documents."
- ``arctic``: snowflake-arctic-embed-l/m-v2.0 ``config_sentence_transformers.json`` query prompt ``query: ``
  (corrected from ``Query: `` in its discussion #1); documents take no prefix. Arctic v1 uses another
  prefix and is not covered.
- ``granite``: granite-embedding models take no prefix.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

PROFILES: dict[str, dict[str, str]] = {
    "none": {"query": "", "document": ""},
    "qwen3-instruct": {"query": "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:", "document": ""},
    "embeddinggemma": {"query": "task: search result | query: ", "document": "title: none | text: "},
    "nomic-v2": {"query": "search_query: ", "document": "search_document: "},
    "granite": {"query": "", "document": ""},
    "arctic": {"query": "query: ", "document": ""},
}
# ``auto`` picks the first matching rule by the (case-folded) model name; no match means raw text.
# qwen3-embedding is raw except at 0.6B: the benchmark in issue #97 measured Hit@1 0.617 -> 0.783 with the
# instruction at 0.6B but 0.817 -> 0.783 (MRR 0.882 -> 0.876) at 4B, and a profile change re-embeds the
# owner's existing 4B cache (about 41 minutes). Sizes that were not measured (for example 8B) stay raw.
AUTO_RULES: tuple[tuple[str, str], ...] = (
    (r"qwen3-embedding.*0\.6b", "qwen3-instruct"),
    (r"qwen3-embedding", "none"),
    (r"embeddinggemma", "embeddinggemma"),
    (r"nomic-embed-text-v2", "nomic-v2"),
    (r"granite-embedding", "granite"),
    (r"arctic-embed-?2|arctic-embed-[lm]-v2", "arctic"),
)
PROFILE_NAMES = ("auto", *PROFILES)
MAX_PREFIX_CHARS = 500


def prefix_error(value: Any, label: str) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_PREFIX_CHARS or re.search(r"[\x00-\x09\x0b-\x1f\x7f]", value):
        return f"{label} must be a string of at most {MAX_PREFIX_CHARS} characters without control characters other than a newline"
    return None


def setting_error(value: Any) -> str | None:
    """Why a ``promptProfile`` setting is invalid, or None: auto, a built-in name, or an object with query/document."""
    if isinstance(value, str):
        return None if value in PROFILE_NAMES else f"promptProfile must be one of {', '.join(PROFILE_NAMES)} or an object with query and document strings"
    if isinstance(value, dict) and set(value) == {"query", "document"}:
        return prefix_error(value["query"], "promptProfile.query") or prefix_error(value["document"], "promptProfile.document")
    return f"promptProfile must be one of {', '.join(PROFILE_NAMES)} or an object with query and document strings"


def auto_profile_name(model: str) -> str:
    folded = model.casefold()
    return next((name for pattern, name in AUTO_RULES if re.search(pattern, folded)), "none")


def resolve_profile(setting: Any, model: str) -> dict[str, str]:
    """The effective profile ``{name, query, document}`` for a validated setting and the model in use."""
    if isinstance(setting, dict):
        return {"name": "custom", "query": setting["query"], "document": setting["document"]}
    name = auto_profile_name(model) if setting in (None, "auto") else setting
    return {"name": name, **PROFILES[name]}


def prompt_of(profile: dict[str, Any] | None) -> dict[str, str]:
    """Just the two prefixes (the part that decides vector spaces); raw text when absent."""
    profile = profile or {}
    return {"query": profile.get("query") or "", "document": profile.get("document") or ""}


def scheme_suffix(profile: dict[str, Any] | None) -> str:
    """Empty for raw text (the pre-profile cache namespace), else a short digest of both prefixes."""
    prompt = prompt_of(profile)
    if not prompt["query"] and not prompt["document"]:
        return ""
    digest = hashlib.sha256(json.dumps(prompt, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return "+prompt-" + digest[:16]


def resolve(settings: dict[str, Any] | None, *, url: str | None = None, model: str | None = None, timeout: float | None = None,
            profile: str | dict[str, str] | None = None, batch_size: int | None = None,
            batch_timeout: float | None = None) -> dict[str, Any]:
    """Effective options of one call: an explicit per-call value wins over ``features.semantic``.

    ``settings`` is ``config_contract.semantic_settings(config)`` (defaults when the config has none).
    ``modelFromConfig`` tells callers whether the model came from the config: only then may a search follow
    the cache's own model while a migration is pending (an explicit model never silently changes)."""
    from config_contract import SEMANTIC_DEFAULTS

    base = settings or {**SEMANTIC_DEFAULTS, "valid": True, "error": None}
    chosen_model = model if model is not None else base["model"]
    chosen_profile = resolve_profile(profile if profile is not None else base["promptProfile"], chosen_model)
    return {"enabled": base["enabled"], "refresh": base["refresh"], "valid": base["valid"], "error": base["error"],
            "url": url if url is not None else base["ollamaUrl"], "model": chosen_model,
            "timeout": float(timeout if timeout is not None else base["queryTimeout"]),
            "batchSize": batch_size if batch_size is not None else base["batchSize"],
            "batchTimeout": float(batch_timeout if batch_timeout is not None else base["batchTimeout"]),
            "profile": chosen_profile, "prompt": prompt_of(chosen_profile),
            "modelFromConfig": model is None}
