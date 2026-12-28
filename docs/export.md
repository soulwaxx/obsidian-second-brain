# Export selected pages

`export` copies pages you select into a new directory outside the vault. It is
optional, runs only when you call it, and shows a preview first. The preview
writes nothing.

```sh
obsidian-second-brain export --vault /path/to/vault \
  --page wiki/decisions/storage.md --prefix wiki/projects/x \
  --output /path/to/new-directory --json
```

Read the page list and the warnings. To write exactly that export, repeat the
same command with the plan hash from the preview:

```sh
obsidian-second-brain export ... --apply --confirm <planHash>
```

Without `--json` the output is the same JSON, indented. This is a command-line
tool only, not an MCP or Pi tool.

`--page` names one page. `--prefix` selects every page under a folder of `wiki/`;
`--prefix wiki` selects the whole wiki. Both can be repeated. `--output` must be
an absolute path that does not exist yet. Its parent must exist, must be outside
the vault and must not contain a symlink. On macOS, `/tmp` and `/var` are
symlinks; use `/private/tmp` or `/private/var`.

## What is exported

- Each selected page, byte for byte, under its `wiki/` path.
- `export-manifest.json`: a format version, each page with its size and SHA-256,
  the warnings and notices. It does not contain the vault path.

New directories have mode `0700` and new files `0600`.

Not exported: pages you did not select, even when a selected page depends on
them; generated `index.md`, `log.md` and `_plan.md`; hidden files and folders,
including `.raw/`; images, attachments and other non-Markdown files; evidence
ledger records; Obsidian settings. Under a prefix, symlinks, hard-linked files
and names that differ only in case or Unicode form are not pages and are left out
without a count.

## Retrieval policy

The live page is judged by [`x-osb-retrieval`](retrieval-policy.md).

| Value | Selected with `--page` | Matched by `--prefix` only |
|---|---|---|
| (no key) | exported | exported |
| `no-recall` | exported, with a warning | exported, with a warning |
| `no-search` | exported, with a warning | left out |
| `withdrawn` or not understood | refused | left out |

The preview gives the number of pages left out, without their names. The
manifest does not mention them. An exported page keeps its `x-osb-retrieval`
key. Other tools ignore it.

## Dependency warnings

A warning does not change the selection and nothing is added for you. Each
warning names the exported page and the target as that page writes it.

| Code | The exported page refers to |
|---|---|
| `link` | a page through a link, wikilink or embed |
| `dependency` | a page in `x-evidence-dependencies` |
| `supersession` | its `superseded_by` page |
| `source` | a `sources` entry that names a file in the vault |
| `asset` | an image or other file through a link or embed |
| `raw` | a file under `.raw/` |
| `ledger` | a claim or source record of the evidence ledger |
| `unchecked` | a declaration or frontmatter that could not be read |

The preview also gives a reason: `missing`, `not-included`, `not-copied`,
`never-exported` or `ambiguous`. For a `not-included` page it adds the path in
`resolved`, unless the page's policy keeps it out of search. The manifest has
neither reason nor resolved path.

At most 200 dependency warnings are listed. `warningTotals` counts all of them
and `omittedWarnings` says how many are not listed. Policy warnings are always
listed.

The check is limited. It does not read HTML tags, reference-style links or
plugin syntax. Aliases and `x-page-id` values are looked up only in exported
pages, so a link by another page's alias is reported as `missing`. A file that
is not a page is not checked for existence.

## Secrets

Every exported page gets the same [secret check](setup.md) as a
guarded write. A likely secret refuses the whole export and names the page, line
and rule, never the value. A page with `secretScan: allow` is exported and gets a
`secret-scan-allowed` warning. The check matches known formats only. Read the
pages before you share them.

## Approval, conflicts and failure

The plan hash covers the vault, the output path, the selection arguments, the
path and bytes of every exported page, and all warnings. If any of these changed
after the preview, apply refuses. Preview again.

Apply writes into a temporary directory `.osb-export-*.tmp` next to the output.
It then reads the written files back, reads the sources again, and renames the
directory to the output name. The rename fails if anything has that name, so it
never replaces a file, directory or symlink. It needs `renameatx_np` (macOS) or
`renameat2` (Linux) support in the filesystem; without it apply refuses.

On a failure, apply removes what it created and publishes nothing. If it cannot
remove everything, for example because another program added a file there, the
message names the directory. If the process is killed, delete the leftover
`.osb-export-*.tmp` directory yourself.

A page edited after the last read is not noticed. The copy holds the earlier
bytes. `published-durability-unconfirmed` means the export is in place but the
final flush to disk failed; check it before you rely on it.

## Limits

At most 1,000 selected pages, 256 KiB per page and 16 MiB of page bytes. Pages
left out by policy under a prefix count against these limits. The wiki can have
at most 10,000 files and folders. Link checking and warnings have fixed limits
too. A limit refuses the export; pages are never silently skipped or cut.

## Exports are plain copies

- They are not updated when a page changes.
- They are not withdrawn when you delete a page or set `withdrawn`. Neither
  action reaches earlier exports.
- They are not access control. Anyone who can read the files has their content.
- Removing a page or an export is not secure erasure. Copies can remain in
  backups, sync services and other programs.

The package keeps no record of where exports went. To undo an export, delete the
output directory yourself.
