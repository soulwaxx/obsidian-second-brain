# Ideas and syntheses

An idea or synthesis combines what several pages say. The package never writes
one and never calls a model. You or your agent write a proposal; the package
lists pages that may be worth combining, checks the proposal mechanically, and
keeps your decision. Everything is offline, explicit and command-line only.

```sh
obsidian-second-brain review ideas scan --vault /path/to/vault --limit 20 --json
obsidian-second-brain review ideas check --proposal /absolute/proposal.json --vault /path/to/vault --json
obsidian-second-brain review inbox add --proposal /absolute/proposal.json --vault /path/to/vault --json
obsidian-second-brain review inbox accept --id ID --evidence-hash HASH --vault /path/to/vault --json
obsidian-second-brain review inbox draft --id ID --evidence-hash HASH --vault /path/to/vault > /absolute/draft.md
```

No command here writes a wiki page.

## Find pages to read together

`review ideas scan` lists groups of 2 to 5 pages that use the same specific
words and do not link to each other. A group states no conclusion. It is a
reading list: the pages together may support something, or nothing.

Each item has:

- `premises`: a hash-bound read reference per page, covering the whole current
  body. You can copy a reference into a proposal.
- `sharedTerms`: up to 10 shared words, shortened as in the
  [compare list](review-compare.md) (`delet` for delete and deleted).
- `commonSupport`: pages that every member links to.
- `reason`: the same fixed sentence for every item.

`status` is `opportunities`, or `insufficient-evidence` when there is no group.
`abstentions` names pairs that share wording but do not give two independent
premises, with the reasons (at most 20 are listed; `abstained` is the number).
`--limit`, `--page` and `--prefix` work as for
[review scan](review.md#bounded-ranked-and-scoped-scans); `total` and
`truncated` say what was left out. `--page` and `--prefix` keep a group when any
of its pages matches.

How groups are chosen:

- Only current pages take part. Pages that are `deprecated`, superseded or
  archived (`x-osb-recall-role: archive`), pages of type `project`, `index` or
  `hub`, and pages excluded by the [retrieval policy](retrieval-policy.md) are
  left out. `no-recall` changes nothing.
- A shared word is specific when 2 to 6 pages use it. A pair needs 5 specific
  words. Each page keeps its 128 heaviest ones.
- A group grows while all members still share 5 words. No two members link to
  each other, and all are independent of each other.
- A page is in at most 2 groups. There are at most 500 groups;
  `groupLimitReached` says when that happened.

The scan refuses the same oversized vaults as
[pair selection](review-pairs.md) and a vault that changes while it is read.

## Write a proposal

A proposal is a JSON file outside the vault:

```json
{
  "kind": "idea",
  "title": "Returned seed may be old",
  "statements": [
    {
      "text": "Testing returned seed would show whether old jars hold weak seed.",
      "premises": [
        {"readRef": {"page": "wiki/returns.md", "expectedHash": "…", "start": 0, "end": 240, "view": "current"},
         "quote": "Returned seed is not tested before it is shelved"},
        {"readRef": {"page": "wiki/germination.md", "expectedHash": "…", "start": 0, "end": 310, "view": "current"},
         "quote": "A germination test uses 20 seeds from each jar"}
      ]
    }
  ]
}
```

`kind` is `idea` (an inference that no page states) or `synthesis` (a combined
account of what pages state). A quote is copied from the page source, including
any Markdown inside it; runs of spaces and line breaks may differ.

Limits: a title of 200 characters; 1 to 20 statements of 1,000 characters; up to
8 premises per statement and 16 pages in all; quotes of 12 to 500 characters.
The file must be an absolute, regular file outside the vault, up to 256 KiB.
Unknown or duplicate keys are refused.

## Check it

`review ideas check` is a **mechanical check**. It does not decide whether a
statement follows from its quotes. A proposal can pass and still be wrong.

Each statement is `supported-by-quotes`, or has `problems`:

| Problem | Meaning |
| --- | --- |
| `no-premise` | The statement cites nothing. |
| `stale-premise` | The page changed or is missing, `deprecated` or superseded, as [evidence premises](evidence-premises.md) defines these states. |
| `unreadable-frontmatter` | The page's frontmatter cannot be read, so its status and sources are unknown. |
| `premise-excluded` | The page is `no-search` or `withdrawn`. Nothing from it is printed. |
| `quote-not-found` | The quote is not inside the referenced span as current text. Struck-through text, HTML and Obsidian (`%%`) comments, `<del>` text and frontmatter do not count, and a quote cannot start or end inside a word or a number. |
| `number-not-in-premises` | A number, date, month or weekday in the statement is in none of its quotes. Checked only when every premise of the statement passed. |
| `premise-not-independent` | Two of the cited pages are not independent. |

A title number that no quote has gives `title-number-not-in-premises`.

Two pages are **not independent** when they are near-copies (half of one page's
five-word runs are in the other), when one declares the other in
`x-evidence-dependencies`, `sources`, `resource` or `source_url`, when both rest
only on the same single declared source, or when the frontmatter or a dependency
declaration of either cannot be read. Ordinary links do not count.

The overall `status` is:

- `checkable`: every statement passed and at least two cited pages are
  independent. It means that a person can now check the reasoning.
- `unsupported`: a statement or the title has a problem.
- `insufficient-evidence`: fewer than two independent pages have a verified
  quote. The check abstains.

`dropped` lists numbers, dates and qualifying words (such as *only*, *unless*,
*about*, *may*, *not*) that are in a statement's quotes but not in its text. It
is a reading aid, not a problem.

Every output about an `idea` has `"inference": true` and
`"label": "inference, not a recorded fact"`.

## Decide and draft

`review inbox add` stores only a `checkable` proposal. See
[ideas in the review inbox](review-inbox.md#ideas-and-syntheses) for identity,
decisions, reopening and the state format.

Accepting an idea publishes nothing. `review inbox draft` needs an accepted,
unchanged item and prints a page: `type: synthesis`, `status: draft`,
[`x-evidence-dependencies`](evidence-dependencies.md) with each premise page's
current hash (and `x-page-id` when it is unique in the vault), and the statements
with links to their premises. The draft of an idea says that it is an inference.
Quotes are not copied into it. Links are relative to the bundle root
(`/concepts/a.md`), which not every Obsidian vault resolves; give
`--target wiki/…/page.md` for links relative to the planned page. With `--json`
the page is the `draft` field.

To publish:

1. Save the draft outside the vault.
2. Have it reviewed with [`review verify`](review-verify.md), with the premise
   pages as sources.
3. Publish it through the existing reviewed batch (inspect, approve, apply).

After publication, [`evidence premises`](evidence-premises.md) lists the page
when a premise changes, goes missing or is retired.

## Limits of the check

- It reads no meaning. A conclusion that does not follow, a reversed negation,
  a wrong unit (`months` for `years`) or a dropped condition passes.
- A qualification outside the quoted words is not seen at all.
- Hidden text is found by its markers, not by rendering the page. Unusual
  mixtures of strikethrough and code can still leave struck text quotable.
- A literal `<!--`, `<del>`, `%%` or `~~` in code or running text can hide the
  text after it, so valid quotes from there are refused. A page that starts with
  a `---` rule instead of frontmatter is `unreadable-frontmatter`.
- Numbers are compared as written. "A fortnight" or "five dozen" against "14"
  or "60" is not recognised. Number words are read in English only, and "two
  pages say" counts as the number 2.
- Near-copy detection misses rewritten copies. Two rewritten copies can count as
  independent premises.
- When a premise page is missing, `list` hides the stored quotes from it. A page
  that was moved and then withdrawn still leaves the statements, which may
  paraphrase it.

## Evaluation

The fixtures are invented and small. The implementer's model wrote the proposals
and the development labels. No label is human-validated.

```sh
python3 tests/experiment_review_ideas.py                     # development part
python3 tests/experiment_review_ideas.py --parts heldout
python3 tests/experiment_review_ideas.py --bench             # timings
```

**Opportunities** run on the 69 pages of `tests/fixtures/review-volume`: 31
groups (30 pairs, one of three) and 3 abstentions for the whole set. The two
thresholds and the exclusion of overview pages were chosen on the development
projects only. Of 12 development groups, 7 are labelled useful, 4 ambiguous and
1 not useful (precision 7 of 8 without the ambiguous ones). This is a tuned
figure.

The 16 held-out groups were labelled once, after the thresholds were fixed, by a
separate agent that saw only the page texts: 8 useful, 4 ambiguous and 4 not
useful (**precision 8 of 12** without the ambiguous ones, lower than on the
development groups). Expect about one group in four to be a waste of time. Both
the pages and the labels come from language models.

**Check**: 15 proposals per part, 12 of them unsound.

| | Development | Held out |
| --- | ---: | ---: |
| unsound proposals refused | 8 of 12 | 8 of 12 |
| sound proposals refused | 1 of 3 | 0 of 3 |

Refused in both parts: wrong number and date, invented quote, quote from another
page, stale premise, copied premise pages and a single page. **Not** refused in
both parts: two unsupported conclusions with real quotes (a claim that does not
follow, and a wrong unit or reversed negation) and two dropped qualifications.
The refused sound development proposal writes "five dozen" for "60". `dropped`
points at one of the two dropped qualifications per part, and also appears on
most other proposals, including sound ones, so it must be read, not counted.

Two held-out proposals first cited one page only, so they could not test what
their names say. They were corrected after that run; the check was not changed.

**Go/no-go.**

- **Go** for the scan as an explicit reading list and the check as an explicit
  filter before a person reads a proposal.
- **No-go** for automatic invocation or generation, and for treating
  `checkable` as support for a conclusion. A person decides every item.

## Cost

Apple M4, macOS 27.3, Python 3.14.11, warm cache, median of five runs, generated
1,000-page vaults (`--bench`). `review scan` is shown for comparison.

| Command | Short pages (0.4 MB) | Long pages (7.4 MB) |
| --- | ---: | ---: |
| `review scan` | 2.59 s, 134 MiB | 10.00 s, 215 MiB |
| `review ideas scan` | 1.54 s, 57 MiB | 6.74 s, 223 MiB |
| `review ideas check`, 2 pages | 0.12 s, 42 MiB | 0.12 s, 42 MiB |
| `review ideas check`, 16 pages | 0.14 s, 42 MiB | 0.15 s, 44 MiB |

`review inbox add` runs the check, then rechecks the premise hashes. `draft`
reads the whole vault only when a premise page has an `x-page-id`.
