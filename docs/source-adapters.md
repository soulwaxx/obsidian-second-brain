# Source capture: resubmission and adapters

`capture-inspect` and `capture-apply` store the files you name as immutable records under
`.raw/agent-captures/`. They read nothing else, use no network, and do not edit wiki pages. They are CLI
commands (also usable from Claude Code and Pi), not MCP or Pi tools. No hook, search or recall runs them.

## Submission status

Each entry of `sources` in the output has a `submission` value:

| Value | Meaning | Effect of apply |
|---|---|---|
| `new` | No verified capture of this path or of these bytes. | Adds a record and a payload. |
| `identical` | This path was already captured with these bytes. | Writes nothing for this source. |
| `changed` | This path was captured before with other bytes, and not yet with these. | Adds a record (and a payload). Earlier ones stay. |
| `same-content` | These bytes were captured from another path, and this path has no earlier capture. | Adds a record. Reuses the payload. |

`earlierContentCount` and `earlierContentHashes` give the other contents captured from the same path (the
list holds at most 20; the count is complete). The list is sorted by hash. **It has no time order**, because
capture records carry no time. So when a file returns to earlier content, it is `identical`, and the list
shows the other revisions. It does not say which revision is the latest.

- Only a record with intact files and completed publication history counts. A failed, unfinished,
  rolled-back, damaged or hand-made record does not. If its journal was deleted, a revision is no longer
  listed. If the history cannot be read or verified, the command refuses.
- A path means the absolute path as given. A moved or renamed file, or another spelling of the path, is a
  new source.
- Hashes are of the stored bytes. With an adapter these are the converted text, so another adapter or
  field selection is also `changed`.
- `identical` needs the same `--page` selection with unchanged pages. Otherwise the record would differ,
  and the command refuses, as before.
- The classification is not part of `planHash`. The hash covers what will be written, so a repeated apply
  with the first hash is still a no-op.

A capture record says **which bytes were captured**. A [source observation](source-baselines.md) says
**when bytes were seen** at a locator, in order. To record that a file went back to older content, or when
it changed, use observations.

## Adapters

`--adapter eml|chat|structured` converts every selected `--source` to plain UTF-8 text. That text is what
is captured. Without `--adapter`, capture stores the file bytes unchanged.

```sh
obsidian-second-brain capture-inspect --source /absolute/path/message.eml --adapter eml --show-text --json
obsidian-second-brain capture-apply   --source /absolute/path/message.eml --adapter eml --plan-hash EXACT_HASH --json
```

**Review before you apply.** `--show-text` adds `sources[].text`: the exact text that would be stored. It
prints your content, so it is off by default. It needs `--adapter`. Without it the output has only counts
and hashes. Pass the same adapter and `--field` options to apply. If the file or the options changed since
inspect, apply refuses.

The stored text starts with the adapter name, its version and the SHA-256 of the original file. A change in
a left-out part (for example an attachment) therefore gives a `changed` submission. The original file is
not stored.

The adapter never follows a link or reference in the content, and opens no second file.

### `eml`

One email message. `From` and `Date` are required.

- Kept headers: `From` (who said it), `To` and `Cc` (who it was said to; all recipients see these),
  `Date`, `Subject`, `Message-ID` (identifies the message). `To` and `Cc` are other people's addresses:
  check them in `--show-text`. You cannot drop one header.
- Kept body: `text/plain` parts that are not attachments.
- Left out and counted: every other header including `Bcc` and `Received` (`omittedHeaders`),
  attachments and named parts, inline images, HTML parts, nested or external messages, other parts.
  MIME preamble and epilogue text is left out and not counted.
- Refused: HTML-only messages (HTML is not converted), no plain-text body, malformed MIME or encoding, an
  invalid `Content-Type` (also one with a comment after the type),
  unknown charsets, repeated kept headers, headers that decode to line breaks or control characters, mbox
  files.

Quoted replies and signatures are part of the body and are kept. The plain-text part can differ from the
HTML part that the sender saw.

### `chat`

One JSON file: a list of messages, or an object with `messages`.

```json
[{"author": "Ann", "timestamp": "2025-01-06T10:00:00+01:00", "text": "Ship it."}]
```

`author` and `text` are required strings. `timestamp` is optional, ISO 8601 with a time zone. Other fields
are left out and counted (`omittedFields`). Message text is indented, so it cannot look like the next
message. Product-specific export formats, directories and sessions are not read. There are no date or
author filters: edit a copy of the file to narrow it.

### `structured`

`.csv` (with a header row), `.jsonl` or `.ndjson` (one object per line), or `.json` (an array). The file
extension selects the format. Records must be flat.

```sh
obsidian-second-brain capture-inspect --source /absolute/path/people.csv --adapter structured \
  --field name --field role --show-text --json
```

Name every field to keep with `--field`. The order of `--field` is the order in the stored text. The fields
apply to all selected sources. Other fields are left out. Only their number is reported, because field
names can be private. Missing fields, nested values, repeated names and uneven CSV rows are refused. Values
are written as text: JSON numbers keep their spelling, but the text `null` and a JSON null look the same.

## Limits

| Limit | Value |
|---|---|
| Sources per run | 20 |
| Original file, and converted text, per source | 1 MiB |
| All originals, and all converted texts | 4 MiB |
| eml: MIME parts / nesting / headers | 100 / 10 / 500 |
| eml: mentions of `multipart/` or `message/` | 50 |
| eml: one kept header | 16,384 characters |
| chat messages | 5,000 |
| structured records / fields per record / `--field` | 10,000 / 100 / 50 |
| JSON nesting | 20 |

An email with a large attachment exceeds the 1 MiB file limit. Save it without the attachment.

## Secrets, conflicts and rollback

- The secret check runs on the text that will be stored. As for every capture it **warns and does not
  block**: read `warnings` before you apply. It runs on files that will be written; a payload that is
  already stored is not checked again. It is pattern matching and misses unknown formats.
- A different file at a destination is refused. Nothing is overwritten.
- An interrupted apply leaves an unfinished batch. The next inspect names its ID. Run
  `batch-recover --batch-id ID` to finish it, or `batch-rollback --batch-id ID` to remove what it wrote.
- A completed capture cannot be rolled back. No command removes it.
