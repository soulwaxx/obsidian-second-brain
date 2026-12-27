# Independent consolidation draft review

`review verify` is an explicit, offline, read-only advisory workflow. It does
not generate a draft, assess truth, publish, or write a wiki page. Prepare a
manifest from the complete set of source pages and a draft file outside the
vault. The author and independent reviewer are self-declared identities; this
is not authentication and cannot prove a review was independent or thorough.

```sh
obsidian-second-brain review verify prepare --source wiki/a.md --source wiki/b.md --draft /absolute/path/draft.md --author Alice
```

Save the returned `manifest` object outside the vault. Give it, the sources,
the exact draft, and `manifestHash` to a separate reviewer. The reviewer must
compare the entire sources and draft for lost facts, qualifications, numbers,
citations, contradictions, history and links, then create a JSON verdict:

```json
{"manifestHash":"<returned hash>","reviewer":"Bob","verdict":"accept","checks":{"lost_facts":"pass","qualifications":"pass","numbers":"pass","citations":"pass","contradictions":"pass","history":"pass","links":"pass"}}
```

Each check must be explicitly `pass` or `fail`; the verdict may be `reject`.
A rejection, a failed or missing check, a matching author/reviewer, or a stale
source, draft or manifest is refused. Re-prepare and independently review
again after any change. Check with:

```sh
obsidian-second-brain review verify check --manifest /absolute/path/manifest.json --verdict /absolute/path/verdict.json
```

A source or draft that is `withdrawn` ([retrieval policy](retrieval-policy.md)),
including an unusable declaration, is refused by `prepare` and `check` without
quoting it. `no-search` and `no-recall` sources that you name are accepted. Only
the sources' and the draft's own frontmatter is checked: links to a withdrawn
page, or text copied from one, are not detected.

Prepare and check each read the sources and draft twice, refusing if a binding
changes between those reads. They do not lock the files or obtain an atomic
multi-file snapshot: a source can change after its final read, including while
the final draft is read, and a draft can change after its final read. They also
cannot detect changes that are reverted between reads. Recheck before handoff;
the existing approved batch workflow must independently check conflicts.

A successful result means only that the supplied attestations and file hashes
matched their respective reads; it does not validate facts, links, citations, authorship,
or future freshness. Use the existing approved batch inspect/approval/apply
workflow for any proposed publication, with its own conflict checks. This
review never authorizes or performs a write.

The integration calls `review_verify.run(vault: Path, args: list[str])`; it
returns a JSON-ready object and raises `ValueError` on refusal. Source hashes
are SHA-256 of whole page bytes using the standard safe snapshot reader;
the manifest hash is SHA-256 of UTF-8 JSON with sorted keys, no extra spaces,
and Unicode preserved. Draft, manifest and verdict inputs must be absolute,
regular files outside the selected vault. No review state is persisted.

Each invocation accepts at most 32 distinct source pages. Each source is limited
to 256 KiB and all source snapshots to 8 MiB per pass; sibling-directory
inspection is limited to 100,000 entries per pass. At most two passes run per
operation, for totals of 16 MiB and 200,000 sibling entries. Paths are limited to 1,024 characters
and 32 levels beneath `wiki`. Only visible canonical wiki Markdown pages are
accepted; generated `index.md`, `log.md`, `_plan.md`, hidden paths, symlinks,
hardlink aliases and ambiguous case/Unicode aliases are refused. The hash binds
the entire current on-disk source page, including its history, not just a
projected passage. Drafts are limited to 1 MiB; each manifest and verdict JSON
file is limited to 256 KiB. JSON nesting is limited to 64 object/array levels.
Limits apply in both prepare and check; exceeding one refuses the whole operation rather than
returning a partial review.
