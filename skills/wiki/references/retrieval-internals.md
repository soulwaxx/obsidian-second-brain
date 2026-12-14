# Retrieval Internals

Page-level BM25 is the default and works without an embedding service. Optional
semantic chunking requires an explicit build with an already-installed local
model; hybrid search is separately opt-in and fuses current chunk candidates
with BM25. Stale chunks are not evidence. If the installed model identity
cannot be verified, compatible unchanged vectors may be retained on disk but
not used, and page-level BM25 remains available. Document builds are manual and
reuse exact compatible projected raw-unit inputs across edits/moves/duplicates;
chunk grouping/source mappings are recomputed and real input costs are reported.
A projection/input-scheme change or legacy pooled cache requires an explicit
compatible build, never silent vector relabeling. Cached searches embed only the
query, not documents or the legacy page-head shortlist. ISO-date queries stay lexical:

```sh
python3 <package-dir>/scripts/obsidian-second-brain.py build --vault <vault-root> \
  --semantic-chunks --ollama-model <installed-model>
python3 <package-dir>/scripts/obsidian-second-brain.py search "query terms" \
  --vault <vault-root> --hybrid --ollama-model <installed-model>
```

Do not install/download a model or send retrieval content to a remote service.
The deterministic boundary benchmark (`python3
<package-dir>/scripts/benchmark-semantic-retrieval.py`) tests fixture logic only;
it is not live model-quality evidence.

The BM25 cache is derived local state under `.vault-meta/retrieval/`; lifecycle
tracking belongs under `.vault-meta/lifecycle/`. With `sync.owner:
"obsidian-git"` both must be effectively ignored in Git, including later negation
rules. With `external` or `none` both live outside the vault and no Git-ignore
check applies. The lifecycle reports exclusion
problems rather than editing ignore rules or staging files. Use reviewed setup
to repair exclusions; already-tracked state needs a deliberate owner-approved
untracking step.

Use package-owned retrieval scripts; vault-local helper copying is no longer
supported. Existing vault-local files and journals are never automatically
deleted or migrated.

Current BM25/semantic inputs and exposed excerpts conservatively mask clear
single-line strikethrough outside literal/code/link contexts. Original notes,
source hashes and character offsets are preserved; ISO-date queries retain raw
historical lexical access. Unmarked old tables or contradictory prose are not
resolved by projection: read temporal context and request consolidation rather
than claiming current facts from page recall or metadata alone. Date-free
historical intent is not inferred. Search/doctor report old-projection caches as
stale and never rebuild them. The private evaluation workflow (package doc `docs/retrieval-evaluation.md`)
is separate from the deterministic boundary benchmark and normal CI.

BM25 indexes Markdown directly without model requests. Hybrid search requires an
installed local model and verified semantic cache. The default is
`embeddinggemma-2:270m`; `--ollama-model` can select another installed model.
Build compatible chunks for the new model before relying on its results.
Requests go only to loopback, without proxies, redirects, or automatic downloads.
Search keeps BM25 results if hybrid retrieval fails. Use `--no-hybrid` to force
BM25 with no model request, and the `index.md` hierarchy if retrieval is unavailable.


## Refresh and query diagnostics

One BM25 refresh follows each validated finalized changed batch when enabled.
   A failed refresh retains a durable retrieval-only retry; do not confuse
   published content/navigation/log with current search. A permitted writer
   finalization or explicit build settles retries without duplicate logging.
   Disabled refresh performs no automatic builds; outside-lifecycle edits remain
   explicit-maintenance work. Search/doctor are always read-only. Read a page by
   its resolved path while its content batch or retrieval refresh is pending
   rather than expecting search to find it. Date queries remain lexical: matching dated
   notes rank first, then relevant dated sections in canonical pages. Query
   qualifiers refine section relevance rather than disabling date priority.
