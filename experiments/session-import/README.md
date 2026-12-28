# Selected session import (issue #145, A41)

**Recommendation: no-go.** Do not ship it, and do not enable any session import.

The prototype can quote chosen messages safely within the limits below. It does
not show enough value over what already exists, and it supports no real client's
session format.

This folder is not in the npm package. Nothing runs it unless you do.

## Method

```sh
tool=experiments/session-import/session_import.py
python3 $tool --session /absolute/session.jsonl                      # outline
python3 $tool --session /absolute/session.jsonl --vault /path/to/vault \
  --output /absolute/draft.md --message m2 m5                        # draft
python3 tests/experiment_session_import.py
```

The input shape is synthetic. The first line is a header, then one message per
line:

```json
{"type": "session", "version": 1}
{"type": "message", "id": "m1", "role": "user", "content": [{"type": "text", "text": "..."}]}
```

- It opens the one named file. A directory, a glob, a symlink (also in a parent
  folder) and a second `--session` are refused. It lists no folder.
- Without `--message` it prints IDs, roles and sizes, and no content.
- Only `user` and `assistant` text of listed messages is copied. Tool calls, tool
  results, system text, reasoning, attachments and other blocks are left out and
  counted. Header metadata is never copied. Absolute, `~/`, `./` and Windows paths
  in the text become `[path]` and are counted.
- `"excluded": true` or `x-osb-retrieval` on the header refuses the session; on a
  message it refuses that message. Only `no-recall` is allowed as a value. Unknown
  keys are refused, so a misspelled marker is not ignored.
- Copied text is in a code fence that the text cannot close, so instructions,
  HTML, links and remote images stay quoted data. Invisible characters are shown.
- The package secret scan runs on the draft. A hit writes nothing and shows the
  kind, not the value.
- The draft is a new file, mode `0600`, outside the selected vault. The tool
  never writes to the vault, never calls a model and never summarizes. You edit
  the draft and decide what to save.
- Input is at most 1 MiB and 2,000 records.

**Approval.** Listing message IDs selects text. It does not approve a wiki write.
Saving anything from the draft goes through the normal reviewed write.

**No passive capture.** A test checks that no hook, extension, skill, script,
agent, plugin manifest or `package.json` refers to the prototype.

## Results

The checks pass on synthetic sessions: excluded sessions and messages, a message
excluded after the outline was shown, malformed and oversized input, secrets,
prompt-injection text, and no listing or opening of neighbouring files.

One usability result counts against it: an outline without content does not tell
you which message is which. In practice you would open the session file first,
and then you can copy the text directly.

## Privacy review

**What sessions contain.** Questions and answers, pasted documents, mail and
logs, source code, command output, file paths with user names, hostnames,
credentials typed or printed by tools, and personal remarks.

**Who could be affected.** The user; colleagues, customers and other people
named or quoted; an employer or client whose material was pasted; owners of any
credential; and everyone who receives the vault through Git, sync or backups.
Those people did not agree to have a conversation kept.

**What the tool cannot catch.**

- Secrets in unknown formats, in prose ("the password is ..."), encoded, or
  split by a space, line break or invisible character. The scan is pattern
  matching only.
- Names, addresses, health, financial or other personal data, and confidential
  business content.
- Relative paths such as `src/app.py`, the rest of a path after a space, and user
  names written as ordinary words.
- Text of a page that is `withdrawn` or `no-search`, or was deleted, when it was
  quoted in the session. The tool cannot link session text to a live page, so it
  cannot apply the [retrieval policy](../../docs/retrieval-policy.md) to it.
- Instructions or other people's text stored inside a `user` message by a client.
- Whether a statement is true. Assistant text is not a source.

**Retention.** The tool changes and deletes nothing. The session file stays where
its client put it. The draft stays until you delete it, also in any sync or backup
that covers its folder. Text saved into the wiki enters Git history, remotes and
backups; withdrawing the page later does not erase it.

**What `wiki-save` already covers.** The
[`wiki-save`](../../skills/wiki-save/SKILL.md) skill saves one selected answer,
decision or insight from the current conversation, without the transcript, through
the guarded and reviewed write path. That covers saving something when you see it
is worth keeping. It does not cover reading an old session file from outside the
current conversation.

## Evidence of need

In the 310 comments then on issue #145 and in issue and pull request titles and bodies,
no user asked to import or summarize sessions. All comments on #145 are by the
maintainer.
[Issue #73](https://github.com/soulwaxx/obsidian-second-brain/issues/73) excluded
automatic capture and LLM session summaries. This prototype does neither, so that
decision does not rule out explicit import. This search cannot see requests made
elsewhere.

## Limits

- No real session file or client format was read or checked. Real formats differ
  per client and can change; each would need its own parser and tests. Many real
  sessions are probably larger than 1 MiB (not measured).
- The vault check covers only the selected vault and its `wiki/` directory.
- Tested on macOS with Python 3.14. On macOS, `/tmp` and `/var` are symlinks, so a
  session named through them is refused; use the `/private/...` path.

## Fallback and what would change the decision

Fallback: use `wiki-save` in the conversation. For an old session, copy the text
you want into your own file, check it, and ask for a normal reviewed write, or
keep it as a source with `capture-inspect` and `capture-apply` (see
[source capture](../../skills/wiki/references/capture-journals.md)). Capture
keeps the text verbatim and only warns about likely secrets. The
[`chat` source adapter](../../docs/source-adapters.md) takes a named export in
its own small JSON shape; it does not read this prototype's sessions.

Reconsider if users report that they often need text from past sessions of one
named client, that the steps above fail them, and that client documents a stable
export format. A next version would need a local content preview to choose
messages, a parser for that export, the same exclusion and secret tests, and it
would stay off by default. A summary made by a model is a separate decision.
