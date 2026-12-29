# Keep a page out of retrieval

A page can ask the package not to retrieve it. Add one key to its frontmatter:

```yaml
---
type: concept
x-osb-retrieval: no-search
---
```

It is optional. A page without the key behaves as before, and nothing sets,
changes or removes the key for you.

| Value | Automatic recall | Search, catalog, generated indexes, review suggestions | Read or outline by exact path |
|---|---|---|---|
| (no key) | yes | yes | yes |
| `no-recall` | no | yes | yes |
| `no-search` | no | no | yes |
| `withdrawn` | no | no | refused |

The `maintenance`, `evidence` and `evidence-report` reports leave a `withdrawn`
page out of every list. If you select it, `evidence` refuses it and
`maintenance` returns no findings. They show a `no-search` page only when you
select it. The wiki lint and the Obsidian compatibility report leave out both.
`doctor` counts such pages but does not name them. When a
visible page declares a dependency on an excluded page, the report repeats the
declared path and names the policy. It does not say that a conclusion is wrong.
`review verify` refuses withdrawn sources and drafts.
[`export`](export.md) copies a `no-search` page only when you name it with
`--page`, leaves withdrawn pages out of a folder selection, and refuses a
withdrawn page that you name.

A reviewed batch can still change a withdrawn page if the caller already knows
its hash, but the MCP review summary hides the difference (`withdrawn: true`)
and an incorrect hash does not reveal the correct one.

Some commands are for checking the whole vault and still name every page:
the CLI command `changes` lists all paths, `source-check` prints the paths of pages that cite a
source, and `okf-upgrade` (its report and `--plan`) prints paths and the
frontmatter values that need a change. They do not print page bodies. Only `changes` is
also available over MCP, in a [filtered form](mcp.md#reports) that names no excluded
or deleted page. `capture-inspect` refuses a withdrawn page as a linked page. `trace` still
shows a claim's own evidence records, which are separate from the page.

A value that cannot be understood counts as `withdrawn`: a misspelled value,
different upper or lower case, a duplicate key, or broken frontmatter that
names the key. Guarded writes reject such a value. Write the key literally at
the top level of the frontmatter. Mentions in the body, comments or nested keys
have no effect.

`status: deprecated` is different. It says that a page is out of date and still
allows historical search. See [frontmatter](../skills/wiki/references/frontmatter.md).

## This is not access control and not erasure

The key controls what this package returns. **It does not protect the file.**
After you set `withdrawn`, the content can still be found in:

- the Markdown file, which any person, program or agent with file access can
  open, including an agent's own read, search and shell tools;
- Obsidian, its search, graph and plugins;
- Git history, remotes, sync services, backups and exports;
- other pages that quote, link to or summarize it, and `wiki/log.md`, which
  records page paths;
- retained source files and evidence records under `.raw/`;
- recovery journals of unfinished reviewed batches, which keep page content
  until the batch is completed or rolled back;
- answers that an agent already gave, and its conversation history.

To remove information, delete it from the file and from each of these places
yourself. The package never deletes pages, history or backups. If a secret was
exposed, replace it; hiding the page is not enough.

## What each part protects against

| Risk | Protection | What remains |
|---|---|---|
| An old search index still contains the page | Every result is checked against the live page before it is returned, so an old index cannot expose it | The old index file keeps the words until it is rebuilt |
| Words of the page stay in the lexical index | Rebuilds leave the text out of the current and historical index and delete the previous historical file | Its path and content hash stay, so that changes can be detected |
| Text or embeddings stay in the semantic cache | The next semantic build or background refresh removes them, even when Ollama is not running, and never sends the page to the embedding service | They stay until that build runs; `doctor` reports how many pages are affected |
| A fallback names the page | Generated indexes and the catalog leave it out; replacement links do not resolve to it | Its folder name can still be visible, and an `index.md` lists it until the next update |
| A query reveals that a hidden page matches | Results, reasons and errors do not mention withheld matches | Someone who can read the cache files can see page paths and hashes |
| A typing error exposes the page | An unknown value counts as `withdrawn` | A misspelled **key name** is an ordinary unknown field and has no effect |
| An agent removes the key | Guarded writes and reviewed batches show the change | Direct file edits are not blocked |
| The page is hidden but its facts are on other pages | None | Withdraw or correct those pages too |

## Apply, check and undo

**Apply.** Add the key, in Obsidian or through a normal guarded edit. It takes
effect for the next search, recall, catalog or read. Two derived files follow:

- **Lexical index.** Rebuilt at the end of an agent run that changed the wiki,
  at the next session start, or with
  `obsidian-second-brain build --vault /path/to/vault`.
- **Generated `index.md` files.** Rebuilt at the end of an agent run that
  changed the wiki. After an edit in Obsidian, the old title and description
  stay listed until then. To update them now, run this from the package folder:
  `python3 skills/wiki/scripts/okf_mw/sync.py /path/to/vault`.

If you use semantic search, also run `build --semantic-chunks`. You can instead
delete `chunks.json` and `chunks.next.json` from the retrieval state directory;
they are derived files, and search uses the lexical index until the next build.

The background refresh also recognizes a page that was moved before it was
excluded, if at least half of its cached passages are unchanged. If you moved
and largely rewrote it, run `build --semantic-chunks`: until then its old text
stays in the cache, and `doctor` counts it. While deleted pages are still cached
and some page is excluded, each refresh reads the whole cache to check for such
moves, which takes about a second and several hundred MB of memory for a
150 MB cache. A semantic build ends that.

**Check.** `doctor --json` reports `retrievalPolicy`: the number of pages per
value, how many values were not understood, and how many excluded or removed
pages are still in the semantic cache. It gives counts, not page names. To list the pages:

```sh
grep -rl 'x-osb-retrieval' /path/to/vault/wiki
```

**Undo.** Remove the key. The page returns after the next rebuild. Its text was
never changed, and stored review decisions about it come back unchanged.

**Upgrade.** Existing pages need no change. The lexical index is rebuilt once,
because an index from an older version has no record of excluded pages.

**Older package versions ignore the key.** If you go back to one, it will index
and return these pages again. Move them out of `wiki/` first. After you return
to a current version, the index is rebuilt without them.

## Rules for new features

Any new feature that searches, suggests, generates, imports or exports page
content must use `scripts/retrieval_policy.py` on the live page and have tests
for each value, for an outdated cache and for its fallback.
